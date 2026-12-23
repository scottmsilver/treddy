"""Deterministic, immutable build-input snapshots for Esp32Tap firmware."""

from __future__ import annotations

import ctypes
import errno
import hashlib
import os
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath


_ESP32_RS = PurePosixPath("hardware/Esp32Tap/firmware/esp32_rs")
_SNAPSHOT_MARKER = ".esp32tap-snapshot-v1"
_ESP32_REFERENCE = PurePosixPath("hardware/Esp32Tap/firmware/esp32")
_CAPTURE_FIXTURES = PurePosixPath("hardware/Esp32Tap/firmware/captures")
_TRACKED_INPUT_PREFIXES = (_ESP32_RS, _ESP32_REFERENCE, _CAPTURE_FIXTURES)
_TRACKED_INPUT_FILES = frozenset(
    {
        PurePosixPath("hardware/Esp32Tap/tools/design.py"),
        PurePosixPath("hardware/Esp32Tap/tests/test_firmware_safety_model.py"),
        PurePosixPath("hardware/Esp32Tap/firmware/PLAN.md"),
        PurePosixPath("hardware/Esp32Tap/firmware/safety_model.py"),
        PurePosixPath("hardware/Esp32Tap/firmware/safety_manifest.schema.json"),
        PurePosixPath("hardware/Esp32Tap/firmware/build_safety_manifest.py"),
    }
)
_GENERATED_PREFIXES = (
    _ESP32_RS / "build",
    _ESP32_RS / "build_qemu_test",
    _ESP32_RS / "build_devkit_bringup",
    _ESP32_RS / "build_hw",
    _ESP32_RS / "build_hw_proxy",
    _ESP32_RS / ".artifacts",
)
_CACHE_PARTS = frozenset(
    {
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".cache",
    }
)
_SECRET_NAMES = frozenset(
    {
        ".env",
        "credentials.json",
        "credentials.toml",
        "credentials.yaml",
        "credentials.yml",
        "secrets.json",
        "secrets.toml",
        "secrets.yaml",
        "secrets.yml",
        "token.json",
    }
)
_SECRET_SUFFIXES = frozenset({".key", ".pem", ".p12", ".pfx"})
_UNTRACKED_INPUT_SUFFIXES = frozenset(
    {
        ".c",
        ".cc",
        ".cmake",
        ".cpp",
        ".csv",
        ".cxx",
        ".h",
        ".hpp",
        ".json",
        ".ld",
        ".lock",
        ".py",
        ".rs",
        ".s",
        ".sh",
        ".toml",
        ".x",
        ".yaml",
        ".yml",
    }
)
_UNTRACKED_INPUT_NAMES = frozenset({"Dockerfile", "Makefile"})
_GATES = (
    ("check_unsafe_budget.py", False),
    ("check_case_parity.py", False),
    ("check_pins.py", False),
    ("check_wdt_chain.py", False),
    ("test_devkit_source_contract.py", True),
)


@dataclass(frozen=True)
class Snapshot:
    root: Path
    digest: str
    paths: tuple[str, ...]
    worktree_key: str


def _commit_tree(root: Path, commit: str) -> dict[str, tuple[str, str, bytes]]:
    if re.fullmatch(r"[0-9a-f]{40}", commit) is None:
        raise ValueError("snapshot commit must be exactly 40 lowercase hex characters")
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "ls-tree", "-rz", "--full-tree", commit],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        raise RuntimeError(f"could not read claimed Git commit {commit}") from exc
    records: dict[str, tuple[str, str, bytes]] = {}
    for raw in result.stdout.split(b"\0"):
        if not raw:
            continue
        try:
            header, raw_path = raw.split(b"\t", 1)
            mode_bytes, kind_bytes, oid_bytes = header.split(b" ", 2)
            mode = mode_bytes.decode("ascii")
            kind = kind_bytes.decode("ascii")
            oid = oid_bytes.decode("ascii")
            relative = _normalise_relative(os.fsdecode(raw_path))
        except (ValueError, UnicodeError) as exc:
            raise RuntimeError(
                "Git commit tree contains malformed input metadata"
            ) from exc
        if relative in records or re.fullmatch(r"[0-9a-f]{40,64}", oid) is None:
            raise RuntimeError("Git commit tree contains ambiguous input metadata")
        records[relative] = (mode, kind, oid_bytes)
    return records


def _commit_blob(root: Path, oid: bytes, relative: str) -> bytes:
    try:
        return subprocess.run(
            ["git", "-C", str(root), "cat-file", "blob", oid.decode("ascii")],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ).stdout
    except (OSError, UnicodeError, subprocess.CalledProcessError) as exc:
        raise RuntimeError(f"could not read claimed Git blob for {relative}") from exc


def verify_snapshot_matches_commit(
    snapshot: Snapshot, repo_root: Path, commit: str
) -> None:
    """Bind one sealed selected-input snapshot to an immutable Git commit."""

    root = _validated_repo_root(repo_root)
    records = _commit_tree(root, commit)
    selected = {
        relative
        for relative in records
        if not _always_excluded(relative) and _in_tracked_build_scope(relative)
    }
    blobs: dict[str, bytes] = {}

    def blob(relative: str) -> bytes:
        if relative not in blobs:
            blobs[relative] = _commit_blob(root, records[relative][2], relative)
        return blobs[relative]

    pending = list(selected)
    while pending:
        relative = pending.pop()
        mode, kind, _ = records[relative]
        if kind != "blob" or mode not in {"100644", "100755", "120000"}:
            raise ValueError(
                f"claimed Git input has unsupported type or mode: {relative}"
            )
        if mode != "120000":
            continue
        target_text = os.fsdecode(blob(relative))
        if os.path.isabs(target_text):
            raise ValueError(f"claimed Git input has absolute symlink: {relative}")
        lexical = os.path.normpath(os.path.join(os.path.dirname(relative), target_text))
        if lexical == ".." or lexical.startswith("../") or os.path.isabs(lexical):
            raise ValueError(f"claimed Git input symlink escapes repo: {relative}")
        target = _normalise_relative(PurePosixPath(lexical).as_posix())
        if target not in records:
            raise ValueError(f"claimed Git input symlink target is absent: {relative}")
        if target not in selected:
            selected.add(target)
            pending.append(target)

    expected_paths = tuple(sorted(selected, key=os.fsencode))
    if snapshot.paths != expected_paths:
        raise ValueError("snapshot input set does not match claimed Git commit")
    selected_frozen = frozenset(expected_paths)
    for relative in expected_paths:
        mode, kind, _ = records[relative]
        if kind != "blob" or mode not in {"100644", "100755", "120000"}:
            raise ValueError(
                f"claimed Git input has unsupported type or mode: {relative}"
            )
        snapshot_kind, content, permissions = _read_input(
            snapshot.root, relative, selected_frozen
        )
        expected_kind = b"L" if mode == "120000" else b"F"
        expected_executable = mode == "100755"
        if (
            snapshot_kind != expected_kind
            or content != blob(relative)
            or (
                snapshot_kind == b"F"
                and bool(permissions & 0o111) != expected_executable
            )
        ):
            raise ValueError(
                f"snapshot input does not match claimed Git commit: {relative}"
            )


def firmware_build_id(snapshot: Snapshot, repo_root: Path) -> str:
    """What the board reports as its version (esp32tap/src/log.rs BUILD_ID).

    The commit that last changed a firmware input, plus `-dirty` unless the
    sealed snapshot is exactly what HEAD holds. A commit that touches no input
    keeps the id, so identical source still gives an identical image."""

    root = _validated_repo_root(repo_root)

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(root), *args],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ).stdout.strip()

    head = git("rev-parse", "--verify", "HEAD")
    scope = [*_TRACKED_INPUT_PREFIXES, *sorted(_TRACKED_INPUT_FILES)]
    commit = git(
        "log", "-1", "--format=%H", head, "--", *(f":(top,literal){p}" for p in scope)
    )
    if re.fullmatch(r"[0-9a-f]{40}", commit) is None:
        raise ValueError("no Git commit touches the firmware inputs")
    try:
        verify_snapshot_matches_commit(snapshot, root, head)
    except ValueError:
        return f"{commit[:10]}-dirty"
    return commit[:10]


def _validated_repo_root(repo_root: Path) -> Path:
    root = Path(repo_root).resolve(strict=True)
    if not root.is_dir():
        raise ValueError(f"repo_root is not a directory: {root}")
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--show-toplevel"],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        raise ValueError(f"repo_root is not a Git worktree: {root}") from exc
    top = Path(result.stdout.strip()).resolve(strict=True)
    if top != root:
        raise ValueError(
            f"repo_root must be the Git worktree root: {root} (top level is {top})"
        )
    return root


def _git_paths(root: Path, *args: str) -> set[str]:
    try:
        result = subprocess.run(
            ["git", "-C", str(root), *args],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        raise RuntimeError(f"could not enumerate Git inputs in {root}") from exc
    paths: set[str] = set()
    for raw in result.stdout.split(b"\0"):
        if not raw:
            continue
        paths.add(_normalise_relative(os.fsdecode(raw)))
    return paths


def _normalise_relative(value: str) -> str:
    path = PurePosixPath(value)
    if (
        path.is_absolute()
        or not path.parts
        or any(part in ("", ".", "..") for part in path.parts)
    ):
        raise ValueError(f"Git returned unsafe repository-relative path: {value!r}")
    normalised = path.as_posix()
    if normalised == ".":
        raise ValueError(f"Git returned unsafe repository-relative path: {value!r}")
    return normalised


def _under(path: PurePosixPath, prefix: PurePosixPath) -> bool:
    return path == prefix or prefix in path.parents


def _always_excluded(relative: str) -> bool:
    path = PurePosixPath(relative)
    if any(_under(path, prefix) for prefix in _GENERATED_PREFIXES):
        return True
    if _under(path, _ESP32_RS) and "target" in path.parts[len(_ESP32_RS.parts) :]:
        return True
    if any(part in _CACHE_PARTS for part in path.parts):
        return True
    name = path.name.lower()
    if name == ".env" or name.startswith(".env."):
        return True
    if name in _SECRET_NAMES or path.suffix.lower() in _SECRET_SUFFIXES:
        return True
    return name.endswith((".pyc", ".pyo"))


def _relevant_untracked(relative: str) -> bool:
    path = PurePosixPath(relative)
    if not _under(path, _ESP32_RS):
        return False
    name = path.name
    if name in _UNTRACKED_INPUT_NAMES:
        return True
    if name.startswith("sdkconfig"):
        return True
    return path.suffix.lower() in _UNTRACKED_INPUT_SUFFIXES


def _generated_legacy_provenance_marker(relative: str) -> bool:
    path = PurePosixPath(relative)
    return (
        path.parent == _ESP32_RS
        and re.fullmatch(
            r"\.artifact-provenance-legacy-(?:build|build_qemu_test|build_devkit_bringup|build_hw|build_hw_proxy)-"
            r"[0-9a-f]{64}\.json",
            path.name,
        )
        is not None
    )


def _generated_legacy_provenance_swap(relative: str) -> bool:
    path = PurePosixPath(relative)
    try:
        below_root = path.relative_to(_ESP32_RS)
    except ValueError:
        return False
    return (
        bool(below_root.parts)
        and re.fullmatch(
            r"\.artifact-provenance-legacy-(?:build|build_qemu_test|build_devkit_bringup|build_hw|build_hw_proxy)-"
            r"[0-9a-f]{64}\.swap",
            below_root.parts[0],
        )
        is not None
    )


def _in_tracked_build_scope(relative: str) -> bool:
    path = PurePosixPath(relative)
    return path in _TRACKED_INPUT_FILES or any(
        _under(path, prefix) for prefix in _TRACKED_INPUT_PREFIXES
    )


def _safe_symlink_target(root: Path, relative: str) -> str:
    link = root / relative
    target_text = os.readlink(link)
    if os.path.isabs(target_text):
        raise ValueError(
            f"absolute symlink is not a build input: {relative} -> {target_text}"
        )
    lexical = os.path.normpath(os.path.join(os.path.dirname(relative), target_text))
    if lexical == ".." or lexical.startswith("../") or os.path.isabs(lexical):
        raise ValueError(
            f"symlink target escapes outside repo: {relative} -> {target_text}"
        )
    target_relative = _normalise_relative(PurePosixPath(lexical).as_posix())
    target = root / target_relative
    try:
        resolved = target.resolve(strict=True)
    except (FileNotFoundError, RuntimeError) as exc:
        raise ValueError(
            f"broken symlink is not a build input: {relative} -> {target_text}"
        ) from exc
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise ValueError(
            f"symlink target resolves outside repo: {relative} -> {target_text}"
        ) from exc
    if resolved.is_dir():
        raise ValueError(
            f"directory symlink is not supported as a build input: {relative} -> {target_text}"
        )
    return target_relative


def _collect_paths(root: Path) -> tuple[str, ...]:
    candidates = _git_paths(root, "ls-files", "-z", "-co", "--exclude-standard")
    tracked = _git_paths(root, "ls-files", "-z", "-c")
    selected = {
        relative
        for relative in candidates
        if not _always_excluded(relative)
        and (
            (relative in tracked and _in_tracked_build_scope(relative))
            or (
                relative not in tracked
                and not _generated_legacy_provenance_marker(relative)
                and not _generated_legacy_provenance_swap(relative)
                and _relevant_untracked(relative)
            )
        )
        and os.path.lexists(root / relative)
    }

    pending = list(selected)
    while pending:
        relative = pending.pop()
        path = root / relative
        mode = path.lstat().st_mode
        if stat.S_ISLNK(mode):
            target_relative = _safe_symlink_target(root, relative)
            if _always_excluded(target_relative):
                raise ValueError(
                    f"symlink target is an excluded generated/cache/secret input: "
                    f"{relative} -> {target_relative}"
                )
            if target_relative not in selected:
                selected.add(target_relative)
                pending.append(target_relative)
        elif not stat.S_ISREG(mode):
            raise ValueError(
                f"build input is not a regular file or symlink: {relative}"
            )
    return tuple(sorted(selected, key=os.fsencode))


def declared_inputs(repo_root: Path) -> tuple[str, ...]:
    """Return the complete, sorted repository-relative build-input set."""

    return _collect_paths(_validated_repo_root(repo_root))


def _record(
    hasher: object,
    relative: str,
    kind: bytes,
    permissions: int,
    content: bytes,
) -> None:
    path_bytes = os.fsencode(relative)
    mode_bytes = f"{permissions:04o}".encode("ascii")
    hasher.update(struct.pack(">Q", len(path_bytes)))
    hasher.update(path_bytes)
    hasher.update(kind)
    hasher.update(struct.pack(">Q", len(mode_bytes)))
    hasher.update(mode_bytes)
    hasher.update(struct.pack(">Q", len(content)))
    hasher.update(content)


def _path_set_digest(paths: tuple[str, ...]) -> str:
    hasher = hashlib.sha256()
    for relative in sorted(paths, key=os.fsencode):
        encoded = os.fsencode(relative)
        hasher.update(struct.pack(">Q", len(encoded)))
        hasher.update(encoded)
    return hasher.hexdigest()


def _snapshot_marker_payload(
    digest: str, worktree_key: str, paths: tuple[str, ...]
) -> bytes:
    return (
        "ESP32TAP_IMMUTABLE_SNAPSHOT\n"
        "version=1\n"
        f"digest={digest}\n"
        f"worktree_key={worktree_key}\n"
        f"path_count={len(paths)}\n"
        f"paths_sha256={_path_set_digest(paths)}\n"
    ).encode("ascii")


def _read_input(
    root: Path, relative: str, selected: frozenset[str]
) -> tuple[bytes, bytes, int]:
    path = root / relative
    before = path.lstat()
    if stat.S_ISLNK(before.st_mode):
        target_relative = _safe_symlink_target(root, relative)
        if target_relative not in selected:
            raise RuntimeError(
                f"symlink target was not selected as a build input: "
                f"{relative} -> {target_relative}"
            )
        content = os.fsencode(os.readlink(path))
        kind = b"L"
        permissions = 0
    elif stat.S_ISREG(before.st_mode):
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(path, flags)
        try:
            opened = os.fstat(descriptor)
            if (
                opened.st_dev,
                opened.st_ino,
                opened.st_mode,
            ) != (
                before.st_dev,
                before.st_ino,
                before.st_mode,
            ):
                raise RuntimeError(
                    f"build input changed before it could be read safely: {relative}"
                )
            with os.fdopen(descriptor, "rb", closefd=False) as stream:
                content = stream.read()
        finally:
            os.close(descriptor)
        kind = b"F"
        permissions = stat.S_IMODE(before.st_mode)
    else:
        raise ValueError(f"build input is not a regular file or symlink: {relative}")
    after = path.lstat()
    identity_before = (
        before.st_dev,
        before.st_ino,
        before.st_mode,
        before.st_size,
        before.st_mtime_ns,
        before.st_ctime_ns,
    )
    identity_after = (
        after.st_dev,
        after.st_ino,
        after.st_mode,
        after.st_size,
        after.st_mtime_ns,
        after.st_ctime_ns,
    )
    if identity_before != identity_after:
        raise RuntimeError(f"build input changed while it was being read: {relative}")
    return kind, content, permissions


def working_digest(repo_root: Path) -> str:
    """Hash current declared path names, types, and bytes (never mtimes)."""

    root = _validated_repo_root(repo_root)
    hasher = hashlib.sha256()
    paths = _collect_paths(root)
    selected = frozenset(paths)
    for relative in paths:
        kind, content, permissions = _read_input(root, relative, selected)
        _record(hasher, relative, kind, permissions, content)
    return hasher.hexdigest()


def _worktree_key(root: Path) -> str:
    return hashlib.sha256(os.fsencode(str(root.resolve(strict=True)))).hexdigest()[:12]


def target_cache(repo_root: Path, kind: str) -> Path:
    """Return the physical-worktree-specific Cargo target cache."""

    if kind not in ("prod", "qemu", "devkit", "hw", "hwproxy"):
        raise ValueError(
            f"unknown target cache kind {kind!r}; expected 'prod', 'qemu', "
            "'devkit', 'hw', or 'hwproxy'"
        )
    root = _validated_repo_root(repo_root)
    return Path("/tmp") / f"esp32tap-target-{_worktree_key(root)}" / kind


def _newest_mtime_ns(root: Path) -> int:
    if not os.path.lexists(root):
        return -1
    newest = root.lstat().st_mtime_ns
    if not root.is_dir():
        return newest
    for directory, dirnames, filenames in os.walk(root, followlinks=False):
        base = Path(directory)
        for name in dirnames + filenames:
            newest = max(newest, (base / name).lstat().st_mtime_ns)
    return newest


def _set_input_mtime(path: Path, mtime_ns: int) -> None:
    if path.is_symlink():
        os.utime(path, ns=(mtime_ns, mtime_ns), follow_symlinks=False)
    else:
        os.utime(path, ns=(mtime_ns, mtime_ns))


def _seal_snapshot_tree(root: Path) -> None:
    for directory, dirnames, filenames in os.walk(
        root, topdown=False, followlinks=False
    ):
        base = Path(directory)
        for name in filenames:
            path = base / name
            if not path.is_symlink():
                path.chmod(stat.S_IMODE(path.stat().st_mode) & 0o555)
        for name in dirnames:
            path = base / name
            if not path.is_symlink():
                path.chmod(stat.S_IMODE(path.stat().st_mode) & 0o555)
        base.chmod(stat.S_IMODE(base.stat().st_mode) & 0o555)


def _restore_tree_owner_write(root: Path, expected_parent: Path) -> None:
    root = root.absolute()
    expected_parent = expected_parent.resolve(strict=True)
    if root.parent.resolve(strict=True) != expected_parent or root == expected_parent:
        raise ValueError(
            f"refusing broad staging cleanup outside {expected_parent}: {root}"
        )
    if not os.path.lexists(root) or root.is_symlink():
        return
    for directory, dirnames, filenames in os.walk(
        root, topdown=False, followlinks=False
    ):
        base = Path(directory)
        for name in dirnames:
            path = base / name
            if not path.is_symlink():
                path.chmod(stat.S_IMODE(path.stat().st_mode) | stat.S_IWUSR)
        base.chmod(stat.S_IMODE(base.stat().st_mode) | stat.S_IWUSR)


def _snapshot_inventory(root: Path) -> tuple[str, ...]:
    paths: list[str] = []
    for directory, dirnames, filenames in os.walk(root, followlinks=False):
        base = Path(directory)
        for name in dirnames:
            path = base / name
            if path.is_symlink():
                paths.append(path.relative_to(root).as_posix())
        for name in filenames:
            path = base / name
            relative = path.relative_to(root).as_posix()
            if relative == _SNAPSHOT_MARKER:
                continue
            mode = path.lstat().st_mode
            if not (stat.S_ISREG(mode) or stat.S_ISLNK(mode)):
                raise ValueError(
                    f"snapshot contains unsupported entry type: {relative}"
                )
            paths.append(relative)
    return tuple(sorted(paths, key=os.fsencode))


def _validate_snapshot_capability(root: Path) -> None:
    marker = root / _SNAPSHOT_MARKER
    try:
        before = marker.lstat()
    except FileNotFoundError as exc:
        raise ValueError(f"snapshot cleanup capability is missing: {marker}") from exc
    if (
        not stat.S_ISREG(before.st_mode)
        or before.st_nlink != 1
        or stat.S_IMODE(before.st_mode) != 0o444
    ):
        raise ValueError(
            f"snapshot cleanup capability must be one sealed, non-symlink "
            f"regular file: {marker}"
        )
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(marker, flags)
    try:
        opened = os.fstat(descriptor)
        if (
            opened.st_dev,
            opened.st_ino,
            opened.st_mode,
            opened.st_nlink,
        ) != (
            before.st_dev,
            before.st_ino,
            before.st_mode,
            before.st_nlink,
        ):
            raise ValueError(
                f"snapshot cleanup capability changed before validation: {marker}"
            )
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            payload = stream.read()
    finally:
        os.close(descriptor)
    after = marker.lstat()
    if (
        after.st_dev,
        after.st_ino,
        after.st_mode,
        after.st_nlink,
        after.st_size,
        after.st_mtime_ns,
    ) != (
        before.st_dev,
        before.st_ino,
        before.st_mode,
        before.st_nlink,
        before.st_size,
        before.st_mtime_ns,
    ):
        raise ValueError(
            f"snapshot cleanup capability changed during validation: {marker}"
        )
    match = re.fullmatch(
        rb"ESP32TAP_IMMUTABLE_SNAPSHOT\n"
        rb"version=1\n"
        rb"digest=([0-9a-f]{64})\n"
        rb"worktree_key=([0-9a-f]{12})\n"
        rb"path_count=([0-9]+)\n"
        rb"paths_sha256=([0-9a-f]{64})\n",
        payload,
    )
    if match is None:
        raise ValueError(f"snapshot cleanup capability has invalid content: {marker}")
    inventory = _snapshot_inventory(root)
    if int(match.group(3)) != len(inventory):
        raise ValueError(
            f"snapshot cleanup capability path count does not match: {marker}"
        )
    if match.group(4).decode("ascii") != _path_set_digest(inventory):
        raise ValueError(
            f"snapshot cleanup capability path identity does not match: {marker}"
        )


def _validated_cleanup_paths(
    snapshot_root: Path, expected_parent: Path
) -> tuple[Path, Path]:
    try:
        parent = Path(expected_parent).absolute().resolve(strict=True)
    except OSError as exc:
        raise ValueError(
            f"snapshot cleanup parent cannot be resolved: {expected_parent}"
        ) from exc
    if not parent.is_dir():
        raise ValueError(f"snapshot cleanup parent is not a directory: {parent}")
    anchor = Path(parent.anchor)
    home = Path.home().resolve(strict=True)
    if (
        parent == anchor
        or len(parent.parts) < 3
        or parent == home
        or os.path.lexists(parent / ".git")
    ):
        raise ValueError(
            f"refusing broad or worktree snapshot cleanup parent: {parent}"
        )

    root = Path(snapshot_root).absolute()
    if root.resolve(strict=False) == parent:
        raise ValueError("snapshot root must not equal its cleanup parent")
    try:
        root_parent = root.parent.resolve(strict=True)
    except OSError as exc:
        raise ValueError(
            f"snapshot root parent cannot be resolved: {root.parent}"
        ) from exc
    if root_parent != parent:
        raise ValueError(
            f"snapshot root must be an exact direct child of cleanup parent "
            f"{parent}: {root}"
        )
    if os.path.lexists(root):
        if root.is_symlink():
            raise ValueError(f"snapshot root must not be a symlink: {root}")
        if not root.is_dir():
            raise ValueError(f"snapshot root is not a directory: {root}")
        if root.resolve(strict=True).parent != parent:
            raise ValueError(f"snapshot root resolves outside cleanup parent: {root}")
        if os.path.lexists(root / ".git"):
            raise ValueError(f"refusing to remove Git repository or worktree: {root}")
        _validate_snapshot_capability(root)
    return root, parent


def remove_snapshot(snapshot_root: Path, expected_parent: Path) -> None:
    """Safely remove one sealed snapshot.

    ``expected_parent`` must resolve to the snapshot's exact, non-broad direct
    parent. A missing snapshot is an idempotent success, but only after all
    parent and path validations have passed. Symlink roots are rejected, and
    internal symlinks are unlinked without following their targets.
    """

    root, parent = _validated_cleanup_paths(snapshot_root, expected_parent)
    if not os.path.lexists(root):
        return
    _restore_tree_owner_write(root, parent)
    if root.is_symlink():
        raise ValueError(f"snapshot root became a symlink during cleanup: {root}")
    _validate_snapshot_capability(root)
    if os.path.lexists(root / ".git"):
        raise ValueError(f"snapshot became a Git repository during cleanup: {root}")
    shutil.rmtree(root)


def _publish_no_replace(staging: Path, destination: Path) -> None:
    if sys.platform != "linux":
        raise RuntimeError(
            "atomic no-replace snapshot publication requires Linux renameat2"
        )
    library = ctypes.CDLL(None, use_errno=True)
    try:
        renameat2 = library.renameat2
    except AttributeError as exc:
        raise RuntimeError(
            "atomic no-replace snapshot publication is unsupported: "
            "libc has no renameat2"
        ) from exc
    renameat2.argtypes = (
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    )
    renameat2.restype = ctypes.c_int
    at_fdcwd = -100
    rename_noreplace = 1
    result = renameat2(
        at_fdcwd,
        os.fsencode(staging),
        at_fdcwd,
        os.fsencode(destination),
        rename_noreplace,
    )
    if result == 0:
        return
    error = ctypes.get_errno()
    if error in (errno.EEXIST, errno.ENOTEMPTY):
        raise FileExistsError(
            error,
            f"snapshot destination already exists: {destination}",
            destination,
        )
    if error in (errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP):
        raise RuntimeError(
            f"atomic no-replace snapshot publication is unsupported for "
            f"{destination.parent}: {os.strerror(error)}"
        )
    raise OSError(error, os.strerror(error), destination)


def create_snapshot(repo_root: Path, destination: Path, target_cache: Path) -> Snapshot:
    """Copy one coherent set of declared bytes to a new snapshot directory."""

    root = _validated_repo_root(repo_root)
    requested_destination = Path(destination).absolute()
    if os.path.lexists(requested_destination):
        raise FileExistsError(
            f"snapshot destination already exists: {requested_destination}"
        )
    destination = requested_destination.resolve(strict=False)
    if destination.is_relative_to(root):
        raise ValueError(f"snapshot destination must not be inside repo: {destination}")
    paths = _collect_paths(root)
    selected = frozenset(paths)
    newest_target = _newest_mtime_ns(Path(target_cache))
    snapshot_mtime = max(time.time_ns(), newest_target + 1)
    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(
        tempfile.mkdtemp(prefix=f".{destination.name}.", dir=destination.parent)
    )
    hasher = hashlib.sha256()
    worktree_key = _worktree_key(root)
    try:
        for relative in paths:
            kind, content, permissions = _read_input(root, relative, selected)
            output = staging / relative
            output.parent.mkdir(parents=True, exist_ok=True)
            if kind == b"L":
                output.symlink_to(os.fsdecode(content))
            else:
                output.write_bytes(content)
                output.chmod(permissions)
            _set_input_mtime(output, snapshot_mtime)
            if output.lstat().st_mtime_ns <= newest_target:
                raise RuntimeError(
                    f"filesystem could not set snapshot input newer than target cache: {relative}"
                )
            _record(hasher, relative, kind, permissions, content)
        digest = hasher.hexdigest()
        marker = staging / _SNAPSHOT_MARKER
        marker.write_bytes(_snapshot_marker_payload(digest, worktree_key, paths))
        marker.chmod(0o444)
        _set_input_mtime(marker, snapshot_mtime)
        _seal_snapshot_tree(staging)
        _validate_snapshot_capability(staging)
        _publish_no_replace(staging, destination)
    except BaseException:
        _restore_tree_owner_write(staging, destination.parent)
        if os.path.lexists(staging):
            shutil.rmtree(staging)
        raise
    return Snapshot(
        root=destination,
        digest=digest,
        paths=paths,
        worktree_key=worktree_key,
    )


def verify_gate_input_completeness(
    snapshot_root: Path, *, include_devkit: bool = False
) -> None:
    """Run every current host gate using only snapshot-local repository paths."""

    root = Path(snapshot_root).resolve(strict=True)
    if not root.is_dir():
        raise ValueError(f"snapshot_root is not a directory: {root}")
    tools = root / Path(_ESP32_RS.as_posix()) / "tools"
    environment = {
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "LC_ALL": os.environ.get("LC_ALL", ""),
        "PATH": os.defpath,
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
        "PYTHONSAFEPATH": "1",
    }
    bootstrap = (
        "import runpy, sys; "
        "sys.path.insert(0, sys.argv[1]); "
        "runpy.run_path(sys.argv[2], run_name='__main__')"
    )
    for gate, devkit_only in _GATES:
        if devkit_only and not include_devkit:
            continue
        script = tools / gate
        if not script.is_file():
            raise RuntimeError(
                f"gate input completeness failed: missing gate {script.relative_to(root)}"
            )
        argv = (
            [sys.executable, "-I", "-S", str(script), "prebuild"]
            if devkit_only
            else [
                sys.executable,
                "-I",
                "-c",
                bootstrap,
                str(script.parent),
                str(script),
            ]
        )
        result = subprocess.run(
            argv,
            cwd=root,
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        if result.returncode:
            output = result.stdout.strip()
            detail = f"\n{output}" if output else ""
            raise RuntimeError(
                f"gate input completeness failed: {gate} exited {result.returncode}{detail}"
            )
