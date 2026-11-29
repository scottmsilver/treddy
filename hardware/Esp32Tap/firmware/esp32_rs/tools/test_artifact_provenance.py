from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest

import artifact_provenance as provenance
from artifact_provenance import (
    BUNDLE_MEMBERS,
    EXIT_INTERNAL,
    EXIT_INVALID,
    EXIT_MISSING,
    EXIT_STALE,
    MANIFEST_NAME,
    Toolchain,
    locked_exec_many,
    make_manifest,
    manifest_bytes,
    publish_generation_atomic,
    shared_bundle,
    verify_locked,
)


TOOLS = Path(__file__).resolve().parent
MODULE = TOOLS / "artifact_provenance.py"


@pytest.fixture
def toolchain() -> Toolchain:
    return Toolchain(
        image_id="sha256:" + "1" * 64,
        recipe_sha256="2" * 64,
        image_tag="esp32tap-rust:build",
        idf_commit="3" * 40,
        rustc_verbose="rustc 1.88.0-dev\ncommit-hash: abc",
        target="xtensa-esp32s3-espidf",
        linker_version="GNU ld 2.43.1",
        esptool_version="esptool.py v4.9.0",
        component_lock_sha256="4" * 64,
        profile="release",
        features=("qemu-test", "ble", "net"),
    )


@pytest.fixture
def layout(tmp_path: Path) -> Iterator[tuple[Path, Path, Path]]:
    root = tmp_path / "repo"
    rs = root / "hardware/Esp32Tap/firmware/esp32_rs"
    rs.mkdir(parents=True)
    staging = rs / "staging-production"
    staging.mkdir()
    for index, member in enumerate(BUNDLE_MEMBERS):
        (staging / member).write_bytes(f"{index}:{member}\n".encode())
    lock = provenance._lock_for_esp32_rs(rs)
    yield root, rs, staging
    fd = -1
    try:
        fd = os.open(lock, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0))
        opened = os.fstat(fd)
        lexical = lock.lstat()
        if (
            stat.S_ISREG(opened.st_mode)
            and opened.st_nlink == 1
            and opened.st_uid == os.geteuid()
            and stat.S_IMODE(opened.st_mode) == 0o600
            and (opened.st_dev, opened.st_ino) == (lexical.st_dev, lexical.st_ino)
        ):
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            lock.unlink()
    except (FileNotFoundError, BlockingIOError, OSError):
        pass
    finally:
        if fd >= 0:
            os.close(fd)


def manifest_for(
    staging: Path,
    toolchain: Toolchain,
    *,
    kind: str = "production",
    digest: str = "a" * 64,
) -> dict:
    selected = toolchain
    if kind == "production":
        selected = replace(toolchain, features=())
    return make_manifest(staging, kind, digest, selected)


def canonical_toolchain_json(toolchain: Toolchain) -> str:
    value = {
        **toolchain.__dict__,
        "features": list(toolchain.features),
    }
    return json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n"


def publish(
    layout: tuple[Path, Path, Path],
    toolchain: Toolchain,
    *,
    kind: str = "production",
) -> tuple[Path, dict]:
    _, rs, staging = layout
    public = (
        rs
        / {
            "production": "build",
            "qemu-test": "build_qemu_test",
            "devkit-bringup": "build_devkit_bringup",
            "hardware": "build_hw",
            "hardware-proxy": "build_hw_proxy",
        }[kind]
    )
    manifest = manifest_for(staging, toolchain, kind=kind)
    publish_generation_atomic(staging, public, manifest)
    return public, manifest


def writable_generation(public: Path) -> Path:
    generation = public.resolve()
    generation.chmod(0o755)
    return generation


def reseal_generation(generation: Path) -> None:
    for member in generation.iterdir():
        if member.is_file() and not member.is_symlink():
            member.chmod(0o444)
    generation.chmod(0o555)


def wait_for_path(path: Path, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not path.exists():
        if time.monotonic() >= deadline:
            raise AssertionError(f"timed out waiting for {path}")
        time.sleep(0.01)


def test_manifest_round_trip_is_exact_canonical_and_deterministic(
    layout: tuple[Path, Path, Path], toolchain: Toolchain
) -> None:
    _, _, staging = layout
    manifest = manifest_for(staging, toolchain)
    encoded = manifest_bytes(manifest)

    assert encoded.endswith(b"\n")
    assert encoded == (
        json.dumps(
            manifest,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        ).encode("ascii")
        + b"\n"
    )
    assert json.loads(encoded) == manifest
    identity = manifest["manifest_sha256"]
    unsigned = dict(manifest)
    unsigned.pop("manifest_sha256")
    assert identity == hashlib.sha256(manifest_bytes(unsigned)).hexdigest()
    assert (
        make_manifest(staging, "production", "a" * 64, replace(toolchain, features=()))
        == manifest
    )
    assert tuple(entry["name"] for entry in manifest["members"]) == BUNDLE_MEMBERS


DEVKIT_SERIAL = (
    "/dev/serial/by-id/"
    "usb-Silicon_Labs_CP2102N_USB_to_UART_Bridge_Controller_"
    "4cd513f253bff0119bc5c57948e9de0f-if00-port0"
)
DEVKIT_GEOMETRY = {
    "chip": "esp32s3",
    "size": 8_388_608,
    "offsets": [0, 32_768, 65_536],
}


def devkit_manifest_for(
    staging: Path,
    toolchain: Toolchain,
    *,
    digest: str = "a" * 64,
    git_commit: str = "5" * 40,
    geometry: dict | None = None,
) -> dict:
    selected = replace(toolchain, features=(), profile="release")
    recipe_id = provenance.make_recipe_id(
        git_commit=git_commit,
        kind="devkit-bringup",
        profile="release",
        input_digest=digest,
        toolchain=selected,
    )
    return make_manifest(
        staging,
        "devkit-bringup",
        digest,
        selected,
        git_commit=git_commit,
        dirty_state="clean",
        profile="release",
        required_serial_device=DEVKIT_SERIAL,
        flash_geometry=geometry or DEVKIT_GEOMETRY,
        recipe_id=recipe_id,
    )


def test_devkit_kind_layout_and_manifest_schema_are_exact(
    layout: tuple[Path, Path, Path], toolchain: Toolchain
) -> None:
    _, _, staging = layout
    assert provenance._KIND_LAYOUT["devkit-bringup"] == (
        "build_devkit_bringup",
        "devkit",
    )
    manifest = devkit_manifest_for(staging, toolchain)
    assert set(manifest) == {
        "schema_version",
        "kind",
        "input_digest",
        "toolchain",
        "members",
        "manifest_sha256",
        "git_commit",
        "dirty_state",
        "profile",
        "required_serial_device",
        "flash_geometry",
        "recipe_id",
    }
    assert manifest["git_commit"] == "5" * 40
    assert manifest["dirty_state"] == "clean"
    assert manifest["profile"] == "release"
    assert manifest["required_serial_device"] == DEVKIT_SERIAL
    assert manifest["flash_geometry"] == DEVKIT_GEOMETRY


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("git_commit", "A" * 40),
        ("git_commit", "5" * 39),
        ("dirty_state", "dirty"),
        ("profile", "debug"),
        ("required_serial_device", "/dev/ttyUSB0"),
        ("flash_geometry", {**DEVKIT_GEOMETRY, "extra": 1}),
        ("flash_geometry", {**DEVKIT_GEOMETRY, "size": True}),
        ("flash_geometry", {**DEVKIT_GEOMETRY, "offsets": [0, 32768, 65537]}),
        ("recipe_id", "F" * 64),
    ],
)
def test_devkit_manifest_fields_are_canonical_and_recipe_bound(
    layout: tuple[Path, Path, Path],
    toolchain: Toolchain,
    field: str,
    value: object,
) -> None:
    _, _, staging = layout
    manifest = devkit_manifest_for(staging, toolchain)
    manifest[field] = value
    unsigned = dict(manifest)
    unsigned.pop("manifest_sha256")
    manifest["manifest_sha256"] = hashlib.sha256(manifest_bytes(unsigned)).hexdigest()
    with pytest.raises(provenance.InvalidError):
        provenance._validate_manifest_object(manifest, expected_kind="devkit-bringup")


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("git_commit", "6" * 40),
        ("kind", "production"),
        ("profile", "diagnostic"),
        ("input_digest", "b" * 64),
        ("image_id", "sha256:" + "9" * 64),
        ("recipe_sha256", "8" * 64),
        ("image_tag", "other/image:tag"),
        ("idf_commit", "7" * 40),
        ("rustc_verbose", "rustc changed"),
        ("target", "changed-target"),
        ("linker_version", "changed-linker"),
        ("esptool_version", "changed-esptool"),
        ("component_lock_sha256", "6" * 64),
        ("toolchain_profile", "debug"),
        ("features", ("unexpected",)),
    ],
)
def test_devkit_recipe_changes_for_every_prebuild_identity_fact(
    toolchain: Toolchain, field: str, value: object
) -> None:
    base_toolchain = replace(toolchain, features=(), profile="release")
    arguments = {
        "git_commit": "5" * 40,
        "kind": "devkit-bringup",
        "profile": "release",
        "input_digest": "a" * 64,
        "toolchain": base_toolchain,
    }
    original = provenance.make_recipe_id(**arguments)
    if field == "toolchain_profile":
        arguments["toolchain"] = replace(base_toolchain, profile=value)
    elif field in base_toolchain.__dict__:
        arguments["toolchain"] = replace(base_toolchain, **{field: value})
    else:
        arguments[field] = value
    assert provenance.make_recipe_id(**arguments) != original


def test_devkit_final_bytes_change_manifest_but_not_prebuild_recipe(
    layout: tuple[Path, Path, Path], toolchain: Toolchain
) -> None:
    _, _, staging = layout
    first = devkit_manifest_for(staging, toolchain)
    (staging / "esp32tap.bin").write_bytes(b"different final linked image\n")
    second = devkit_manifest_for(staging, toolchain)
    assert first["recipe_id"] == second["recipe_id"]
    assert first["members"] != second["members"]
    assert first["manifest_sha256"] != second["manifest_sha256"]


def test_devkit_publication_is_independent_sealed_stale_and_exact_kind(
    layout: tuple[Path, Path, Path], toolchain: Toolchain
) -> None:
    _, rs, staging = layout
    public = rs / "build_devkit_bringup"
    manifest = devkit_manifest_for(staging, toolchain)
    publish_generation_atomic(staging, public, manifest)
    assert os.readlink(public).startswith(".artifacts/devkit/")
    assert not (rs / "build").exists()
    assert not (rs / "build_qemu_test").exists()
    assert stat.S_IMODE(public.resolve().stat().st_mode) == 0o555
    assert all(
        stat.S_IMODE(path.stat().st_mode) == 0o444
        for path in public.resolve().iterdir()
    )
    expected = replace(toolchain, features=(), profile="release")
    assert verify_locked(public, expected, "a" * 64).ok
    assert verify_locked(public, expected, "b" * 64).code == EXIT_STALE

    renamed = rs / "build"
    public.rename(renamed)
    assert verify_locked(renamed, expected, "a" * 64).code == EXIT_INVALID


@pytest.mark.parametrize("source_kind", ["production", "qemu-test"])
def test_devkit_name_rejects_copied_or_renamed_other_kind_bundle(
    layout: tuple[Path, Path, Path], toolchain: Toolchain, source_kind: str
) -> None:
    source, _ = publish(layout, toolchain, kind=source_kind)
    _, rs, _ = layout
    devkit = rs / "build_devkit_bringup"
    devkit.symlink_to(os.readlink(source))
    expected = replace(toolchain, features=(), profile="release")
    assert verify_locked(devkit, expected, "a" * 64).code == EXIT_INVALID


@pytest.mark.parametrize(
    ("mutation", "code"),
    [
        ("missing_bundle", EXIT_MISSING),
        ("missing_manifest", EXIT_MISSING),
        ("stale", EXIT_STALE),
        ("malformed", EXIT_INVALID),
        ("missing_member", EXIT_INVALID),
        ("extra_member", EXIT_INVALID),
        ("changed_member", EXIT_INVALID),
    ],
)
def test_verification_exit_classification(
    layout: tuple[Path, Path, Path],
    toolchain: Toolchain,
    mutation: str,
    code: int,
) -> None:
    public, _ = publish(layout, toolchain)
    bundle = public
    if mutation == "missing_bundle":
        public.unlink()
    elif mutation == "missing_manifest":
        generation = writable_generation(public)
        (bundle / MANIFEST_NAME).unlink()
        reseal_generation(generation)
    elif mutation == "malformed":
        manifest_path = bundle / MANIFEST_NAME
        manifest_path.chmod(0o644)
        manifest_path.write_text("{", encoding="utf-8")
        manifest_path.chmod(0o444)
    elif mutation == "missing_member":
        generation = writable_generation(public)
        (bundle / BUNDLE_MEMBERS[0]).unlink()
        reseal_generation(generation)
    elif mutation == "extra_member":
        generation = writable_generation(public)
        (bundle / "extra.bin").write_bytes(b"extra")
        reseal_generation(generation)
    elif mutation == "changed_member":
        member = bundle / BUNDLE_MEMBERS[0]
        member.chmod(0o644)
        member.write_bytes(b"changed")
        member.chmod(0o444)

    result = verify_locked(
        bundle,
        replace(toolchain, features=()),
        "b" * 64 if mutation == "stale" else "a" * 64,
    )
    assert result.code == code


@pytest.mark.parametrize("unsafe", ["symlink", "hardlink", "directory", "fifo"])
def test_bundle_members_must_be_regular_non_symlink_single_link_files(
    layout: tuple[Path, Path, Path], toolchain: Toolchain, unsafe: str
) -> None:
    public, _ = publish(layout, toolchain)
    generation = writable_generation(public)
    member = public / BUNDLE_MEMBERS[0]
    member.unlink()
    if unsafe == "symlink":
        member.symlink_to(BUNDLE_MEMBERS[1])
    elif unsafe == "hardlink":
        os.link(public / BUNDLE_MEMBERS[1], member)
    elif unsafe == "directory":
        member.mkdir()
    else:
        os.mkfifo(member)
    reseal_generation(generation)

    assert (
        verify_locked(public, replace(toolchain, features=()), "a" * 64).code
        == EXIT_INVALID
    )


def test_manifest_must_be_safe_regular_single_link_file(
    layout: tuple[Path, Path, Path], toolchain: Toolchain
) -> None:
    public, _ = publish(layout, toolchain)
    generation = writable_generation(public)
    manifest = public / MANIFEST_NAME
    contents = manifest.read_bytes()
    manifest.unlink()
    target = public / "manifest-target"
    target.write_bytes(contents)
    manifest.symlink_to(target.name)
    reseal_generation(generation)

    assert (
        verify_locked(public, replace(toolchain, features=()), "a" * 64).code
        == EXIT_INVALID
    )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("image_id", "sha256:" + "9" * 64),
        ("recipe_sha256", "8" * 64),
        ("image_tag", "other:tag"),
        ("idf_commit", "7" * 40),
        ("rustc_verbose", "rustc other"),
        ("target", "different-target"),
        ("linker_version", "different linker"),
        ("esptool_version", "different esptool"),
        ("component_lock_sha256", "6" * 64),
        ("profile", "debug"),
        ("features", ("different",)),
    ],
)
def test_each_toolchain_fact_mismatch_is_invalid(
    layout: tuple[Path, Path, Path],
    toolchain: Toolchain,
    field: str,
    value: object,
) -> None:
    public, _ = publish(layout, toolchain)
    expected = replace(toolchain, features=())
    expected = replace(expected, **{field: value})
    assert verify_locked(public, expected, "a" * 64).code == EXIT_INVALID


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("schema_version", 99),
        ("kind", "qemu-test"),
        ("input_digest", "not-a-digest"),
    ],
)
def test_manifest_schema_kind_and_digest_are_strictly_validated(
    layout: tuple[Path, Path, Path],
    toolchain: Toolchain,
    field: str,
    value: object,
) -> None:
    public, manifest = publish(layout, toolchain)
    manifest[field] = value
    unsigned = dict(manifest)
    unsigned.pop("manifest_sha256")
    manifest["manifest_sha256"] = hashlib.sha256(manifest_bytes(unsigned)).hexdigest()
    manifest_path = public / MANIFEST_NAME
    manifest_path.chmod(0o644)
    manifest_path.write_bytes(manifest_bytes(manifest))
    manifest_path.chmod(0o444)

    assert (
        verify_locked(public, replace(toolchain, features=()), "a" * 64).code
        == EXIT_INVALID
    )


def test_toolchain_sorts_features_and_rejects_duplicates_and_ambiguous_values(
    toolchain: Toolchain,
) -> None:
    assert replace(toolchain, features=("net", "ble")).features == ("ble", "net")
    with pytest.raises(ValueError, match="duplicate"):
        replace(toolchain, features=("net", "net"))
    with pytest.raises(ValueError):
        replace(toolchain, features=(" net",))
    with pytest.raises(ValueError):
        replace(toolchain, features=("NET",))
    with pytest.raises(ValueError):
        replace(toolchain, recipe_sha256="ABC")
    with pytest.raises(ValueError):
        replace(toolchain, image_id="mutable-image-name")
    with pytest.raises(ValueError):
        replace(toolchain, image_tag="image tag")


def test_lock_path_matches_build_script_physical_worktree_algorithm(
    layout: tuple[Path, Path, Path],
) -> None:
    root, rs, _ = layout
    expected = Path("/tmp") / (
        "esp32tap-build-"
        + hashlib.md5(str(rs.resolve()).encode(), usedforsecurity=False).hexdigest()[
            :12
        ]
        + ".lock"
    )
    assert provenance.lock_path(root, "production") == expected
    assert provenance.lock_path(root, "qemu-test") == expected


def test_shared_lock_blocks_exclusive_and_exception_releases(
    layout: tuple[Path, Path, Path],
) -> None:
    root, _, _ = layout
    lock = provenance.lock_path(root, "production")
    with pytest.raises(RuntimeError):
        with shared_bundle(root, "production"):
            probe = open(lock, "a+")
            try:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(probe.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                raise RuntimeError("release me")
            finally:
                probe.close()
    probe = open(lock, "a+")
    try:
        fcntl.flock(probe.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        probe.close()


def test_publish_with_caller_owned_exclusive_fd_does_not_self_deadlock(
    layout: tuple[Path, Path, Path],
    toolchain: Toolchain,
) -> None:
    root, rs, staging = layout
    manifest = manifest_for(staging, toolchain)
    source = (
        "import fcntl,json,os;"
        "from pathlib import Path;"
        "from artifact_provenance import lock_path,publish_generation_atomic;"
        f"root=Path({str(root)!r});"
        "fd=os.open(lock_path(root,'production'),os.O_RDWR|os.O_CREAT,0o600);"
        "os.set_inheritable(fd,True);fcntl.flock(fd,fcntl.LOCK_EX);"
        f"publish_generation_atomic(Path({str(staging)!r}),"
        f"Path({str(rs / 'build')!r}),json.loads({json.dumps(manifest)!r}),"
        "lock_fd=fd)"
    )
    environment = os.environ.copy()
    environment["PYTHONPATH"] = str(TOOLS)

    completed = subprocess.run(
        [sys.executable, "-c", source],
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=5,
    )
    assert completed.returncode == 0, completed.stderr
    assert (rs / "build").is_symlink()


def test_publish_accepts_exact_ofd_inherited_from_parent_owner(
    layout: tuple[Path, Path, Path],
    toolchain: Toolchain,
) -> None:
    root, rs, staging = layout
    manifest = manifest_for(staging, toolchain)
    fd = os.open(
        provenance.lock_path(root, "production"),
        os.O_RDWR | os.O_CREAT,
        0o600,
    )
    try:
        os.set_inheritable(fd, True)
        fcntl.flock(fd, fcntl.LOCK_EX)
        source = (
            "import json;"
            "from pathlib import Path;"
            "from artifact_provenance import publish_generation_atomic;"
            f"publish_generation_atomic(Path({str(staging)!r}),"
            f"Path({str(rs / 'build')!r}),json.loads({json.dumps(manifest)!r}),"
            f"lock_fd={fd})"
        )
        environment = os.environ.copy()
        environment["PYTHONPATH"] = str(TOOLS)
        completed = subprocess.run(
            [sys.executable, "-c", source],
            env=environment,
            pass_fds=(fd,),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=5,
        )
    finally:
        os.close(fd)
    assert completed.returncode == 0, completed.stderr
    assert (rs / "build").is_symlink()


@pytest.mark.parametrize("mode", ["wrong", "shared", "noninheritable"])
def test_publish_rejects_incorrect_caller_lock_fd(
    layout: tuple[Path, Path, Path],
    toolchain: Toolchain,
    tmp_path: Path,
    mode: str,
) -> None:
    root, rs, staging = layout
    path = (
        tmp_path / "wrong.lock"
        if mode == "wrong"
        else provenance.lock_path(root, "production")
    )
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        os.set_inheritable(fd, mode != "noninheritable")
        fcntl.flock(fd, fcntl.LOCK_SH if mode == "shared" else fcntl.LOCK_EX)
        with pytest.raises(provenance.InvalidError, match="lock"):
            publish_generation_atomic(
                staging,
                rs / "build",
                manifest_for(staging, toolchain),
                lock_fd=fd,
            )
    finally:
        os.close(fd)


def test_publish_rejects_unlocked_fd_even_when_other_fd_owns_same_lock(
    layout: tuple[Path, Path, Path],
    toolchain: Toolchain,
) -> None:
    root, rs, staging = layout
    path = provenance.lock_path(root, "production")
    owner = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    unlocked = os.open(path, os.O_RDWR)
    try:
        os.set_inheritable(owner, True)
        os.set_inheritable(unlocked, True)
        fcntl.flock(owner, fcntl.LOCK_EX)
        with pytest.raises(provenance.InvalidError, match="exclusive"):
            publish_generation_atomic(
                staging,
                rs / "build",
                manifest_for(staging, toolchain),
                lock_fd=unlocked,
            )
    finally:
        os.close(unlocked)
        os.close(owner)


def test_open_locked_creates_exact_private_regular_lock(
    tmp_path: Path,
) -> None:
    path = tmp_path / "artifact.lock"
    fd = provenance._open_locked(path, fcntl.LOCK_EX, True)
    try:
        info = os.fstat(fd)
        lexical = path.lstat()
        assert stat.S_ISREG(info.st_mode)
        assert stat.S_IMODE(info.st_mode) == 0o600
        assert info.st_uid == os.geteuid()
        assert info.st_nlink == 1
        assert (info.st_dev, info.st_ino) == (lexical.st_dev, lexical.st_ino)
        assert os.get_inheritable(fd)
    finally:
        os.close(fd)


def test_open_locked_safely_normalizes_owned_0664_lock(
    tmp_path: Path,
) -> None:
    path = tmp_path / "artifact.lock"
    path.write_bytes(b"")
    path.chmod(0o664)

    fd = provenance._open_locked(path, fcntl.LOCK_SH, False)
    try:
        info = os.fstat(fd)
        assert stat.S_IMODE(info.st_mode) == 0o600
        assert (info.st_dev, info.st_ino) == (
            path.lstat().st_dev,
            path.lstat().st_ino,
        )
    finally:
        os.close(fd)


def test_publish_accepts_shell_created_0664_inherited_build_lock(
    layout: tuple[Path, Path, Path],
    toolchain: Toolchain,
) -> None:
    root, rs, staging = layout
    lock = provenance.lock_path(root, "production")
    manifest = manifest_for(staging, toolchain)
    source = (
        "import json;"
        "from pathlib import Path;"
        "from artifact_provenance import publish_generation_atomic;"
        f"publish_generation_atomic(Path({str(staging)!r}),"
        f"Path({str(rs / 'build')!r}),json.loads({json.dumps(manifest)!r}),"
        "lock_fd=9)"
    )
    script = (
        "set -eu\n"
        "umask 0002\n"
        f"exec 9>{shlex.quote(str(lock))}\n"
        "flock -x 9\n"
        f"exec {shlex.quote(sys.executable)} -c {shlex.quote(source)}"
    )
    environment = os.environ.copy()
    environment["PYTHONPATH"] = str(TOOLS)

    completed = subprocess.run(
        ["bash", "-c", script],
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=5,
    )
    try:
        assert completed.returncode == 0, completed.stderr
        assert stat.S_IMODE(lock.stat().st_mode) == 0o600
        assert (rs / "build").is_symlink()
    finally:
        if os.path.lexists(lock):
            info = lock.lstat()
            if (
                stat.S_ISREG(info.st_mode)
                and info.st_nlink == 1
                and info.st_uid == os.geteuid()
            ):
                lock.chmod(0o600)


@pytest.mark.parametrize("unsafe", ["symlink", "hardlink", "owner"])
def test_open_locked_rejects_unsafe_lock_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    unsafe: str,
) -> None:
    path = tmp_path / "artifact.lock"
    target = tmp_path / "target"
    target.write_bytes(b"unchanged")
    if unsafe == "symlink":
        path.symlink_to(target)
    else:
        path.write_bytes(b"")
        path.chmod(0o600)
        if unsafe == "hardlink":
            os.link(path, tmp_path / "second-link")
        elif unsafe == "owner":
            monkeypatch.setattr(os, "geteuid", lambda: path.stat().st_uid + 1)

    with pytest.raises(provenance.InvalidError, match="lock"):
        provenance._open_locked(path, fcntl.LOCK_EX, False)
    assert target.read_bytes() == b"unchanged"


def test_open_locked_rejects_path_replacement_between_open_and_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "artifact.lock"
    path.write_bytes(b"")
    path.chmod(0o600)
    real_open = os.open
    replaced = False

    def replace_after_open(target: os.PathLike[str] | str, *args: object) -> int:
        nonlocal replaced
        fd = real_open(target, *args)
        if Path(target) == path and not replaced:
            replaced = True
            path.unlink()
            path.write_bytes(b"replacement")
            path.chmod(0o600)
        return fd

    monkeypatch.setattr(os, "open", replace_after_open)
    with pytest.raises(provenance.InvalidError, match="lock"):
        provenance._open_locked(path, fcntl.LOCK_EX, False)


def test_locked_exec_child_inherits_lock_until_it_exits(
    layout: tuple[Path, Path, Path], toolchain: Toolchain, tmp_path: Path
) -> None:
    root, _, _ = layout
    publish(layout, toolchain)
    ready = tmp_path / "ready"
    code = (
        "import pathlib,time;"
        f"pathlib.Path({str(ready)!r}).write_text('ready');"
        "time.sleep(.6)"
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = str(TOOLS)
    expected = replace(toolchain, features=())
    expected_json = canonical_toolchain_json(expected)
    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            (
                "import json;"
                "from pathlib import Path;"
                "import artifact_provenance as p;"
                "facts=json.loads(" + repr(expected_json) + ");"
                "facts['features']=tuple(facts['features']);"
                "p._current_input_digest=lambda _:'a'*64;"
                "p._current_toolchain=lambda _,_kind:p.Toolchain(**facts);"
                f"p.locked_exec(Path({str(root)!r}),'production',"
                f"[{sys.executable!r},'-c',{code!r}])"
            ),
        ],
        env=env,
    )
    try:
        wait_for_path(ready)
        probe = open(provenance.lock_path(root, "production"), "a+")
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(probe.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            probe.close()
        assert proc.wait(timeout=5) == 0
        probe = open(provenance.lock_path(root, "production"), "a+")
        try:
            fcntl.flock(probe.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            probe.close()
    finally:
        proc.kill()
        proc.wait()


def test_exec_many_sorts_unique_kinds_and_preserves_two_fds(
    layout: tuple[Path, Path, Path],
    toolchain: Toolchain,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, rs, staging = layout
    publish(layout, toolchain)
    qemu_staging = rs / "staging-qemu"
    qemu_staging.mkdir()
    for member in BUNDLE_MEMBERS:
        (qemu_staging / member).write_bytes((staging / member).read_bytes())
    qemu_expected = replace(toolchain, profile="qemu-release")
    publish_generation_atomic(
        qemu_staging,
        rs / "build_qemu_test",
        make_manifest(qemu_staging, "qemu-test", "a" * 64, qemu_expected),
    )
    seen: list[tuple[int, ...]] = []
    current_order: list[str] = []
    lock_info = provenance.lock_path(root, "production").stat()

    def fake_exec(_file: str, argv: list[str]) -> None:
        inheritable = tuple(
            fd
            for fd in range(3, 256)
            if provenance._fd_is_open_and_inheritable(fd)
            and (os.fstat(fd).st_dev, os.fstat(fd).st_ino)
            == (lock_info.st_dev, lock_info.st_ino)
        )
        assert len(inheritable) == 2
        for fd in inheritable:
            fdinfo = Path(f"/proc/self/fdinfo/{fd}").read_text(encoding="ascii")
            assert "FLOCK  ADVISORY  READ" in fdinfo
        seen.append(inheritable)
        probe = os.open(provenance.lock_path(root, "production"), os.O_RDWR)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(probe)
        raise provenance._ExecIntercept

    def current(_root: Path, kind: str) -> Toolchain:
        current_order.append(kind)
        return (
            replace(toolchain, features=()) if kind == "production" else qemu_expected
        )

    monkeypatch.setattr(os, "execvp", fake_exec)
    monkeypatch.setattr(provenance, "_current_input_digest", lambda _root: "a" * 64)
    monkeypatch.setattr(
        provenance,
        "_current_toolchain",
        current,
    )
    with pytest.raises(provenance._ExecIntercept):
        locked_exec_many(
            root,
            ("qemu-test", "production"),
            [sys.executable, "-c", "pass"],
        )
    assert len(seen[0]) == 2
    assert current_order == ["production", "qemu-test"]


@pytest.mark.parametrize("mismatched_kind", ["production", "qemu-test"])
def test_exec_many_rejects_either_kind_specific_toolchain_mismatch(
    layout: tuple[Path, Path, Path],
    toolchain: Toolchain,
    monkeypatch: pytest.MonkeyPatch,
    mismatched_kind: str,
) -> None:
    root, rs, staging = layout
    production = replace(toolchain, features=())
    publish(layout, toolchain)
    qemu_staging = rs / "staging-qemu"
    qemu_staging.mkdir()
    for member in BUNDLE_MEMBERS:
        (qemu_staging / member).write_bytes((staging / member).read_bytes())
    publish_generation_atomic(
        qemu_staging,
        rs / "build_qemu_test",
        make_manifest(qemu_staging, "qemu-test", "a" * 64, toolchain),
    )

    def current(_root: Path, kind: str) -> Toolchain:
        expected = production if kind == "production" else toolchain
        if kind == mismatched_kind:
            return replace(expected, profile="current-profile-changed")
        return expected

    monkeypatch.setattr(provenance, "_current_input_digest", lambda _root: "a" * 64)
    monkeypatch.setattr(provenance, "_current_toolchain", current)
    monkeypatch.setattr(
        provenance.os,
        "execvp",
        lambda *_args: pytest.fail("exec must not run for kind mismatch"),
    )
    with pytest.raises(provenance.InvalidError):
        locked_exec_many(root, ("production", "qemu-test"), ["true"])


@pytest.mark.parametrize(
    ("mode", "error"),
    [
        ("toolchain", provenance.InvalidError),
        ("digest", provenance.StaleError),
    ],
)
def test_locked_exec_rejects_current_fact_or_source_drift_before_exec(
    layout: tuple[Path, Path, Path],
    toolchain: Toolchain,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    error: type[Exception],
) -> None:
    root, _, _ = layout
    publish(layout, toolchain)
    current = replace(toolchain, features=())
    if mode == "toolchain":
        current = replace(current, linker_version="current linker changed")
    monkeypatch.setattr(provenance, "_current_toolchain", lambda _root, _kind: current)
    monkeypatch.setattr(
        provenance,
        "_current_input_digest",
        lambda _root: ("b" if mode == "digest" else "a") * 64,
    )
    monkeypatch.setattr(
        provenance.os,
        "execvp",
        lambda *_args: pytest.fail("exec must not run for drift"),
    )

    with pytest.raises(error):
        provenance.locked_exec(root, "production", ["true"])


def test_publication_uses_digest_generation_and_relative_symlink(
    layout: tuple[Path, Path, Path], toolchain: Toolchain
) -> None:
    public, manifest = publish(layout, toolchain)
    expected = Path(".artifacts/prod") / manifest["manifest_sha256"]
    assert public.is_symlink()
    assert Path(os.readlink(public)) == expected
    generation = public.parent / expected
    assert set(path.name for path in generation.iterdir()) == {
        *BUNDLE_MEMBERS,
        MANIFEST_NAME,
    }
    assert (generation / MANIFEST_NAME).read_bytes() == manifest_bytes(manifest)
    assert stat.S_IMODE(generation.stat().st_mode) == 0o555
    assert all(
        stat.S_IMODE((generation / name).stat().st_mode) == 0o444
        for name in (*BUNDLE_MEMBERS, MANIFEST_NAME)
    )


@pytest.mark.parametrize("target", ["generation", "manifest", "member"])
def test_verification_rejects_writable_generation_content(
    layout: tuple[Path, Path, Path],
    toolchain: Toolchain,
    target: str,
) -> None:
    public, _ = publish(layout, toolchain)
    generation = public.resolve()
    selected = {
        "generation": generation,
        "manifest": generation / MANIFEST_NAME,
        "member": generation / BUNDLE_MEMBERS[0],
    }[target]
    selected.chmod(selected.stat().st_mode | stat.S_IWUSR)

    assert (
        verify_locked(public, replace(toolchain, features=()), "a" * 64).code
        == EXIT_INVALID
    )


def test_verification_rejects_oversize_manifest_before_reading_contents(
    layout: tuple[Path, Path, Path],
    toolchain: Toolchain,
) -> None:
    public, _ = publish(layout, toolchain)
    manifest = public.resolve() / MANIFEST_NAME
    manifest.chmod(0o644)
    with manifest.open("r+b") as output:
        output.truncate(provenance.MAX_MANIFEST_BYTES + 1)
    manifest.chmod(0o444)

    result = verify_locked(public, replace(toolchain, features=()), "a" * 64)
    assert result.code == EXIT_INVALID
    assert "size limit" in result.message


@pytest.mark.parametrize("member", BUNDLE_MEMBERS)
def test_manifest_rejects_member_above_kind_specific_limit_before_hashing(
    layout: tuple[Path, Path, Path],
    toolchain: Toolchain,
    member: str,
) -> None:
    staging = layout[2]
    with (staging / member).open("r+b") as output:
        output.truncate(provenance.MEMBER_MAX_BYTES[member] + 1)

    with pytest.raises(provenance.InvalidError, match="size limit"):
        manifest_for(staging, toolchain)


def deterministic_growing_reader(
    monkeypatch: pytest.MonkeyPatch,
    path: Path,
    *,
    growth: bytes = b"x" * 16,
) -> tuple[dict[str, int], int]:
    identity = path.stat()
    append_fd = os.open(path, os.O_WRONLY | os.O_APPEND)
    real_read = os.read
    observed = {"calls": 0, "bytes": 0}

    def grow_before_read(fd: int, count: int) -> bytes:
        opened = os.fstat(fd)
        if (opened.st_dev, opened.st_ino) != (
            identity.st_dev,
            identity.st_ino,
        ):
            return real_read(fd, count)
        observed["calls"] += 1
        if observed["calls"] > 12:
            raise AssertionError("reader continued beyond its deterministic cap")
        os.write(append_fd, growth)
        block = real_read(fd, count)
        observed["bytes"] += len(block)
        return block

    monkeypatch.setattr(os, "read", grow_before_read)
    return observed, append_fd


def test_hashing_growing_member_stops_inside_limit_loop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    member = tmp_path / "esp32tap.bin"
    member.write_bytes(b"a")
    monkeypatch.setitem(provenance.MEMBER_MAX_BYTES, member.name, 32)
    observed, append_fd = deterministic_growing_reader(monkeypatch, member)
    try:
        with pytest.raises(provenance.InvalidError, match="size limit"):
            provenance._hash_file(member)
    finally:
        os.close(append_fd)

    assert observed["bytes"] <= 33


def test_reading_growing_manifest_stops_before_accumulating_past_limit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest = tmp_path / MANIFEST_NAME
    manifest.write_bytes(b"a")
    observed, append_fd = deterministic_growing_reader(monkeypatch, manifest)
    try:
        with pytest.raises(provenance.InvalidError, match="size limit"):
            provenance._read_safe_bytes(manifest, "artifact manifest", limit=32)
    finally:
        os.close(append_fd)

    assert observed["bytes"] <= 33


def test_copying_growing_member_never_writes_beyond_expected_size(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "esp32tap.bin"
    destination = tmp_path / "copy.bin"
    source.write_bytes(b"a")
    monkeypatch.setitem(provenance.MEMBER_MAX_BYTES, source.name, 32)
    observed, append_fd = deterministic_growing_reader(monkeypatch, source)
    expected = {
        "name": source.name,
        "sha256": hashlib.sha256(b"a").hexdigest(),
        "size": 1,
    }
    try:
        with pytest.raises(provenance.InvalidError, match="size limit|manifest"):
            provenance._copy_member(source, destination, expected)
    finally:
        os.close(append_fd)

    assert destination.stat().st_size <= expected["size"]
    assert observed["bytes"] <= expected["size"] + 1


@pytest.mark.parametrize(
    "mutation",
    [
        {"image_tag": "x" * (provenance.MAX_TOOLCHAIN_SCALAR_LENGTH + 1)},
        {
            "features": tuple(
                f"f{index}" for index in range(provenance.MAX_FEATURE_COUNT + 1)
            )
        },
        {"features": ("f" * (provenance.MAX_FEATURE_NAME_LENGTH + 1),)},
    ],
)
def test_toolchain_rejects_bounded_field_overflow(
    toolchain: Toolchain,
    mutation: dict[str, object],
) -> None:
    with pytest.raises(ValueError, match="maximum|many"):
        replace(toolchain, **mutation)


def test_publication_failure_before_swap_preserves_old_generation(
    layout: tuple[Path, Path, Path],
    toolchain: Toolchain,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    public, _ = publish(layout, toolchain)
    old_target = os.readlink(public)
    _, _, staging = layout
    (staging / BUNDLE_MEMBERS[0]).write_bytes(b"new bytes")
    manifest = manifest_for(staging, toolchain)

    def fail(point: str) -> None:
        if point == "before_link_swap":
            raise OSError("injected")

    monkeypatch.setattr(provenance, "_failure_point", fail)
    with pytest.raises(provenance.InternalError):
        publish_generation_atomic(staging, public, manifest)
    assert public.is_symlink()
    assert os.readlink(public) == old_target


@pytest.mark.parametrize(
    "point",
    [
        "after_generation",
        "after_legacy_backup",
        "before_link_swap",
        "after_link_swap",
        "before_commit",
    ],
)
def test_legacy_directory_migration_failure_keeps_available_state_and_evidence(
    layout: tuple[Path, Path, Path],
    toolchain: Toolchain,
    monkeypatch: pytest.MonkeyPatch,
    point: str,
) -> None:
    _, rs, staging = layout
    public = rs / "build"
    public.mkdir()
    marker = public / "tracked-old"
    marker.write_text("old", encoding="utf-8")
    manifest = manifest_for(staging, toolchain)

    def fail(actual: str) -> None:
        if actual == point:
            raise OSError("injected")

    monkeypatch.setattr(provenance, "_failure_point", fail)
    with pytest.raises(provenance.InternalError):
        publish_generation_atomic(staging, public, manifest)
    assert os.path.lexists(public)
    if public.is_symlink():
        assert (public / MANIFEST_NAME).is_file()
    else:
        assert public.is_dir()
        assert marker.read_text(encoding="utf-8") == "old"
    evidence = list(rs.glob(".artifact-provenance-legacy-build-*"))
    if point == "after_generation":
        assert not evidence
    else:
        assert len(evidence) == 2


def test_successful_legacy_migration_retires_backup_without_deleting_contents(
    layout: tuple[Path, Path, Path], toolchain: Toolchain
) -> None:
    _, rs, _ = layout
    public = rs / "build"
    public.mkdir()
    (public / "tracked-old").write_text("old", encoding="utf-8")
    nested = public / "nested"
    nested.mkdir()
    (nested / "keep").write_text("nested", encoding="utf-8")
    publish(layout, toolchain)

    retired = list((rs / ".artifacts").glob(".retired-legacy-build-*"))
    assert public.is_symlink()
    assert (public / MANIFEST_NAME).is_file()
    assert len(retired) == 1
    assert (retired[0] / "tracked-old").read_text(encoding="utf-8") == "old"
    assert (retired[0] / "nested" / "keep").read_text(encoding="utf-8") == "nested"
    markers = list(rs.glob(".artifact-provenance-legacy-build-*.json"))
    assert len(markers) == 1
    assert stat.S_IMODE(markers[0].lstat().st_mode) == 0o400
    assert not list(rs.glob(".artifact-provenance-legacy-build-*.swap"))


@pytest.mark.parametrize(
    ("kind", "public_name", "features"),
    [
        ("hardware", "build_hw", ("ble", "net")),
        ("hardware-proxy", "build_hw_proxy", ("ble", "net", "proxy-only")),
    ],
)
def test_hardware_kinds_retire_a_legacy_directory_and_publish_their_link(
    layout: tuple[Path, Path, Path],
    toolchain: Toolchain,
    kind: str,
    public_name: str,
    features: tuple[str, ...],
) -> None:
    _, rs, staging = layout
    public = rs / public_name
    public.mkdir()
    (public / "esp32tap.bin").write_text("old main-era image", encoding="utf-8")
    manifest = make_manifest(
        staging, kind, "a" * 64, replace(toolchain, features=features)
    )
    publish_generation_atomic(staging, public, manifest)

    assert public.is_symlink()
    assert os.readlink(public).startswith(".artifacts/" + {
        "hardware": "hw",
        "hardware-proxy": "hwproxy",
    }[kind] + "/")
    published = json.loads((public / MANIFEST_NAME).read_text(encoding="utf-8"))
    assert published["kind"] == kind
    assert published["toolchain"]["features"] == sorted(features)
    retired = list((rs / ".artifacts").glob(f".retired-legacy-{public_name}-*"))
    assert len(retired) == 1
    assert (retired[0] / "esp32tap.bin").read_text(encoding="utf-8") == (
        "old main-era image"
    )


def test_legacy_migration_is_never_lexically_absent(
    layout: tuple[Path, Path, Path],
    toolchain: Toolchain,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, rs, staging = layout
    public = rs / "build"
    public.mkdir()
    (public / "tracked-old").write_text("old", encoding="utf-8")
    absent: list[bool] = []
    stop = threading.Event()

    def watch() -> None:
        while not stop.is_set():
            if not os.path.lexists(public):
                absent.append(True)

    original = provenance._failure_point

    def widen(point: str) -> None:
        if point in {"after_legacy_exchange", "after_link_swap"}:
            time.sleep(0.04)
        original(point)

    monkeypatch.setattr(provenance, "_failure_point", widen)
    watcher = threading.Thread(target=watch, daemon=True)
    watcher.start()
    try:
        publish_generation_atomic(staging, public, manifest_for(staging, toolchain))
    finally:
        stop.set()
        watcher.join(timeout=2)
    assert not absent
    assert public.is_symlink()


@pytest.mark.parametrize(
    "point",
    [
        "after_generation",
        "before_link_swap",
        "after_legacy_exchange",
        "after_legacy_backup",
        "after_link_swap",
        "before_commit",
        "after_link_fsync",
        "after_commit",
    ],
)
def test_legacy_crash_evidence_is_ignored_by_subsequent_publish(
    layout: tuple[Path, Path, Path],
    toolchain: Toolchain,
    point: str,
) -> None:
    _, rs, staging = layout
    public = rs / "build"
    public.mkdir()
    (public / "tracked-old").write_text("recover me", encoding="utf-8")
    manifest = manifest_for(staging, toolchain)
    source = (
        "import json,os;"
        "from pathlib import Path;"
        "import artifact_provenance as p;"
        "p._failure_point=lambda point: os._exit(77) "
        f"if point=={point!r} else None;"
        f"p.publish_generation_atomic(Path({str(staging)!r}),"
        f"Path({str(public)!r}),json.loads({json.dumps(manifest)!r}))"
    )
    environment = os.environ.copy()
    environment["PYTHONPATH"] = str(TOOLS)
    completed = subprocess.run(
        [sys.executable, "-c", source],
        env=environment,
        timeout=5,
    )

    assert completed.returncode == 77
    assert os.path.lexists(public)
    if public.is_symlink():
        assert (public / MANIFEST_NAME).is_file()
    else:
        assert public.is_dir()
        assert (public / "tracked-old").read_text(encoding="utf-8") == "recover me"

    evidence = [
        *rs.glob(".artifact-provenance-legacy-build-*"),
        *(rs / ".artifacts").glob(".retired-legacy-build-*"),
    ]
    identities = {
        path: (path.lstat().st_dev, path.lstat().st_ino, path.lstat().st_mode)
        for path in evidence
    }

    publish_generation_atomic(staging, public, manifest)
    assert public.is_symlink()
    assert (public / MANIFEST_NAME).is_file()
    for path, identity in identities.items():
        current = path.lstat()
        assert (current.st_dev, current.st_ino, current.st_mode) == identity


def test_publish_never_consumes_unrelated_broad_prefix_directory(
    layout: tuple[Path, Path, Path],
    toolchain: Toolchain,
) -> None:
    _, rs, _ = layout
    unrelated = rs / ".build.tmp-unrelated-user-data"
    unrelated.mkdir()
    keep = unrelated / "keep"
    keep.write_text("user data", encoding="utf-8")

    publish(layout, toolchain)

    assert keep.read_text(encoding="utf-8") == "user data"


@pytest.mark.parametrize("marker_kind", ["malformed", "symlink"])
def test_publish_ignores_forged_marker_and_changed_prior_path(
    layout: tuple[Path, Path, Path],
    toolchain: Toolchain,
    tmp_path: Path,
    marker_kind: str,
) -> None:
    _, rs, _ = layout
    token = "0" * 64
    prefix = f".artifact-provenance-legacy-build-{token}"
    leftover = rs / f"{prefix}.swap"
    leftover.mkdir()
    keep = leftover / "keep"
    keep.write_text("do not consume", encoding="utf-8")
    marker = rs / f"{prefix}.json"
    if marker_kind == "malformed":
        marker.write_text("{}\n", encoding="ascii")
        marker.chmod(0o400)
    else:
        outside = tmp_path / "outside-marker"
        outside.write_text("{}\n", encoding="ascii")
        marker.symlink_to(outside)

    marker_info = marker.lstat()
    publish(layout, toolchain)

    assert keep.read_text(encoding="utf-8") == "do not consume"
    current = marker.lstat()
    assert (current.st_dev, current.st_ino) == (marker_info.st_dev, marker_info.st_ino)


def test_publish_ignores_forged_valid_marker_without_public_commit_state(
    layout: tuple[Path, Path, Path],
    toolchain: Toolchain,
) -> None:
    _, rs, _ = layout
    token = "1" * 64
    prefix = f".artifact-provenance-legacy-build-{token}"
    leftover = rs / f"{prefix}.swap"
    leftover.mkdir()
    keep = leftover / "keep"
    keep.write_text("do not consume", encoding="utf-8")
    info = leftover.lstat()
    marker = rs / f"{prefix}.json"
    marker.write_text(
        json.dumps(
            {
                "legacy_dev": info.st_dev,
                "legacy_ino": info.st_ino,
                "public_name": "build",
                "schema_version": 1,
                "target": ".artifacts/prod/" + "a" * 64,
                "token": token,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        + "\n",
        encoding="ascii",
    )
    marker.chmod(0o400)

    marker_info = marker.lstat()
    leftover_info = leftover.lstat()
    publish(layout, toolchain)

    assert keep.read_text(encoding="utf-8") == "do not consume"
    assert (marker.lstat().st_dev, marker.lstat().st_ino) == (
        marker_info.st_dev,
        marker_info.st_ino,
    )
    assert (leftover.lstat().st_dev, leftover.lstat().st_ino) == (
        leftover_info.st_dev,
        leftover_info.st_ino,
    )


def test_forged_valid_public_marker_cannot_move_unrelated_swap(
    layout: tuple[Path, Path, Path],
    toolchain: Toolchain,
) -> None:
    _, rs, _ = layout
    public, _ = publish(layout, toolchain)
    token = "2" * 64
    prefix = f".artifact-provenance-legacy-build-{token}"
    leftover = rs / f"{prefix}.swap"
    leftover.mkdir()
    (leftover / "tracked-old").write_text("old", encoding="utf-8")
    legacy_info = leftover.lstat()
    marker = rs / f"{prefix}.json"
    marker.write_text(
        json.dumps(
            {
                "legacy_dev": legacy_info.st_dev,
                "legacy_ino": legacy_info.st_ino,
                "public_name": "build",
                "schema_version": 1,
                "target": os.readlink(public),
                "token": token,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        + "\n",
        encoding="ascii",
    )
    marker.chmod(0o400)
    marker_info = marker.lstat()
    leftover_info = leftover.lstat()
    publish_generation_atomic(layout[2], public, manifest_for(layout[2], toolchain))

    assert public.is_symlink()
    assert (public / MANIFEST_NAME).is_file()
    assert (leftover / "tracked-old").read_text(encoding="utf-8") == "old"
    assert (marker.lstat().st_dev, marker.lstat().st_ino) == (
        marker_info.st_dev,
        marker_info.st_ino,
    )
    assert (leftover.lstat().st_dev, leftover.lstat().st_ino) == (
        leftover_info.st_dev,
        leftover_info.st_ino,
    )
    assert not os.path.lexists(rs / ".artifacts" / f".retired-legacy-build-{token}")


@pytest.mark.parametrize("collision_kind", ["swap", "marker", "retired"])
def test_fresh_legacy_token_collision_fails_without_overwrite(
    layout: tuple[Path, Path, Path],
    toolchain: Toolchain,
    monkeypatch: pytest.MonkeyPatch,
    collision_kind: str,
) -> None:
    _, rs, staging = layout
    public = rs / "build"
    public.mkdir()
    (public / "tracked-old").write_text("old", encoding="utf-8")
    artifacts = rs / ".artifacts"
    artifacts.mkdir(exist_ok=True)
    token = "f" * 64
    swap, marker, retired = provenance._legacy_transaction_paths(
        rs, artifacts, "build", token
    )
    collision = {"swap": swap, "marker": marker, "retired": retired}[collision_kind]
    if collision_kind == "marker":
        collision.write_text("unrelated", encoding="utf-8")
    else:
        collision.mkdir()
        (collision / "keep").write_text("unrelated", encoding="utf-8")
    collision_info = collision.lstat()
    monkeypatch.setattr(provenance.secrets, "token_hex", lambda _size: token)

    with pytest.raises(provenance.ArtifactError):
        publish_generation_atomic(staging, public, manifest_for(staging, toolchain))

    current = collision.lstat()
    assert (current.st_dev, current.st_ino) == (
        collision_info.st_dev,
        collision_info.st_ino,
    )
    if collision_kind == "marker":
        assert collision.read_text(encoding="utf-8") == "unrelated"
    else:
        assert (collision / "keep").read_text(encoding="utf-8") == "unrelated"
    assert public.is_dir() and not public.is_symlink()
    assert (public / "tracked-old").read_text(encoding="utf-8") == "old"


def test_legacy_migration_fails_closed_without_rename_exchange(
    layout: tuple[Path, Path, Path],
    toolchain: Toolchain,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, rs, staging = layout
    public = rs / "build"
    public.mkdir()
    marker = public / "tracked-old"
    marker.write_text("old", encoding="utf-8")

    def unavailable(_left: Path, _right: Path) -> None:
        raise provenance.InternalError("RENAME_EXCHANGE unavailable")

    monkeypatch.setattr(provenance, "_rename_exchange", unavailable)
    with pytest.raises(provenance.InternalError, match="unavailable"):
        publish_generation_atomic(staging, public, manifest_for(staging, toolchain))
    assert public.is_dir() and not public.is_symlink()
    assert marker.read_text(encoding="utf-8") == "old"


def test_existing_symlink_update_is_never_lexically_absent(
    layout: tuple[Path, Path, Path],
    toolchain: Toolchain,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, rs, staging = layout
    public, _ = publish(layout, toolchain)
    old_target = os.readlink(public)
    (staging / BUNDLE_MEMBERS[0]).write_bytes(b"new generation")
    manifest = manifest_for(staging, toolchain)
    expected_targets = {
        old_target,
        str(Path(".artifacts/prod") / manifest["manifest_sha256"]),
    }
    stop = threading.Event()
    absent: list[bool] = []
    observed: set[str] = set()

    def watch() -> None:
        while not stop.is_set():
            if not os.path.lexists(public):
                absent.append(True)
                continue
            try:
                observed.add(os.readlink(public))
            except FileNotFoundError:
                absent.append(True)

    original = provenance._failure_point

    def widen(point: str) -> None:
        if point in {"after_legacy_backup", "before_link_swap", "after_link_swap"}:
            time.sleep(0.04)
        original(point)

    monkeypatch.setattr(provenance, "_failure_point", widen)
    watcher = threading.Thread(target=watch, daemon=True)
    watcher.start()
    try:
        publish_generation_atomic(staging, public, manifest)
    finally:
        stop.set()
        watcher.join(timeout=2)
    assert not watcher.is_alive()
    assert not absent
    assert observed == expected_targets


@pytest.mark.parametrize("point", ["after_link_swap", "before_commit"])
def test_existing_symlink_precommit_failure_atomically_restores_old_link(
    layout: tuple[Path, Path, Path],
    toolchain: Toolchain,
    monkeypatch: pytest.MonkeyPatch,
    point: str,
) -> None:
    _, _, staging = layout
    public, _ = publish(layout, toolchain)
    old_target = os.readlink(public)
    (staging / BUNDLE_MEMBERS[0]).write_bytes(b"replacement")

    def fail(actual: str) -> None:
        if actual == point:
            raise OSError("precommit")

    monkeypatch.setattr(provenance, "_failure_point", fail)
    with pytest.raises(provenance.InternalError):
        publish_generation_atomic(staging, public, manifest_for(staging, toolchain))
    assert public.is_symlink()
    assert os.readlink(public) == old_target


def test_postcommit_failure_returns_success_with_new_durable_link(
    layout: tuple[Path, Path, Path],
    toolchain: Toolchain,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, staging = layout
    public, _ = publish(layout, toolchain)
    (staging / BUNDLE_MEMBERS[0]).write_bytes(b"replacement")
    manifest = manifest_for(staging, toolchain)

    def fail(point: str) -> None:
        if point == "after_commit":
            raise OSError("postcommit")

    monkeypatch.setattr(provenance, "_failure_point", fail)
    publish_generation_atomic(staging, public, manifest)
    assert os.readlink(public) == str(
        Path(".artifacts/prod") / manifest["manifest_sha256"]
    )


def test_postcommit_rollback_link_fsync_error_does_not_report_failure(
    layout: tuple[Path, Path, Path],
    toolchain: Toolchain,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, rs, staging = layout
    public, _ = publish(layout, toolchain)
    (staging / BUNDLE_MEMBERS[0]).write_bytes(b"replacement")
    manifest = manifest_for(staging, toolchain)
    committed = False
    real_fsync_dir = provenance._fsync_dir

    def mark(point: str) -> None:
        nonlocal committed
        if point == "after_commit":
            committed = True

    def fail_cleanup_fsync(path: Path) -> None:
        if committed and path == rs:
            raise RuntimeError("postcommit fsync")
        real_fsync_dir(path)

    monkeypatch.setattr(provenance, "_failure_point", mark)
    monkeypatch.setattr(provenance, "_fsync_dir", fail_cleanup_fsync)
    publish_generation_atomic(staging, public, manifest)
    assert os.readlink(public) == str(
        Path(".artifacts/prod") / manifest["manifest_sha256"]
    )


def test_precommit_link_fsync_failure_restores_old_link(
    layout: tuple[Path, Path, Path],
    toolchain: Toolchain,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, rs, staging = layout
    public, _ = publish(layout, toolchain)
    old_target = os.readlink(public)
    (staging / BUNDLE_MEMBERS[0]).write_bytes(b"replacement")
    armed = False
    real_fsync_dir = provenance._fsync_dir

    def arm(point: str) -> None:
        nonlocal armed
        if point == "after_link_swap":
            armed = True

    def fail_link_fsync(path: Path) -> None:
        if armed and path == rs:
            raise OSError("link fsync")
        real_fsync_dir(path)

    monkeypatch.setattr(provenance, "_failure_point", arm)
    monkeypatch.setattr(provenance, "_fsync_dir", fail_link_fsync)
    with pytest.raises(provenance.InternalError):
        publish_generation_atomic(staging, public, manifest_for(staging, toolchain))
    assert os.readlink(public) == old_target


def test_postcommit_legacy_retire_fsync_failure_returns_success(
    layout: tuple[Path, Path, Path],
    toolchain: Toolchain,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, rs, staging = layout
    public = rs / "build"
    public.mkdir()
    (public / "tracked-old").write_text("recover me", encoding="utf-8")
    retired = False
    real_rename = provenance._rename_noreplace
    real_fsync_dir = provenance._fsync_dir

    def track_rename(source: Path, destination: Path) -> None:
        nonlocal retired
        real_rename(source, destination)
        if Path(destination).name.startswith(".retired-legacy-"):
            retired = True

    def fail_retire_fsync(path: Path) -> None:
        if retired and path == rs / ".artifacts":
            raise OSError("retire fsync")
        real_fsync_dir(path)

    monkeypatch.setattr(provenance, "_rename_noreplace", track_rename)
    monkeypatch.setattr(provenance, "_fsync_dir", fail_retire_fsync)
    publish_generation_atomic(staging, public, manifest_for(staging, toolchain))
    backups = list((rs / ".artifacts").glob(".retired-legacy-build-*"))
    assert public.is_symlink()
    assert len(backups) == 1
    assert (backups[0] / "tracked-old").read_text(encoding="utf-8") == "recover me"


@pytest.mark.parametrize(
    "bad",
    [
        "outside_staging",
        "outside_public",
        "symlink_staging",
        "traversal_manifest",
        "destination_collision",
    ],
)
def test_publication_refuses_unsafe_layout_and_collisions(
    layout: tuple[Path, Path, Path],
    toolchain: Toolchain,
    tmp_path: Path,
    bad: str,
) -> None:
    _, rs, staging = layout
    public = rs / "build"
    manifest = manifest_for(staging, toolchain)
    if bad == "outside_staging":
        staging = tmp_path / "outside"
        staging.mkdir()
        for member in BUNDLE_MEMBERS:
            (staging / member).write_bytes(b"x")
    elif bad == "outside_public":
        public = tmp_path / "build"
    elif bad == "symlink_staging":
        real = staging
        staging = rs / "linked-staging"
        staging.symlink_to(real.name)
    elif bad == "traversal_manifest":
        manifest["members"][0]["name"] = "../escape"
    else:
        generation = rs / ".artifacts/prod" / manifest["manifest_sha256"]
        generation.mkdir(parents=True)
        (generation / "wrong").write_bytes(b"wrong")

    with pytest.raises((provenance.InvalidError, provenance.InternalError)):
        publish_generation_atomic(staging, public, manifest)


def test_publication_refuses_symlinked_artifact_store(
    layout: tuple[Path, Path, Path],
    toolchain: Toolchain,
    tmp_path: Path,
) -> None:
    _, rs, staging = layout
    outside = tmp_path / "outside-artifacts"
    outside.mkdir()
    (rs / ".artifacts").symlink_to(outside, target_is_directory=True)

    with pytest.raises(provenance.InvalidError, match="artifact"):
        publish_generation_atomic(
            staging,
            rs / "build",
            manifest_for(staging, toolchain),
        )
    assert not list(outside.iterdir())


def test_verification_rejects_noncanonical_public_link(
    layout: tuple[Path, Path, Path], toolchain: Toolchain
) -> None:
    public, _ = publish(layout, toolchain)
    target = Path(os.readlink(public))
    public.unlink()
    public.symlink_to(target.parent / ".." / target.parent.name / target.name)

    assert (
        verify_locked(public, replace(toolchain, features=()), "a" * 64).code
        == EXIT_INVALID
    )


def test_verification_rejects_real_public_build_directory(
    layout: tuple[Path, Path, Path], toolchain: Toolchain
) -> None:
    public, _ = publish(layout, toolchain)
    generation = public.resolve()
    public.unlink()
    shutil.copytree(generation, public)

    assert (
        verify_locked(public, replace(toolchain, features=()), "a" * 64).code
        == EXIT_INVALID
    )


@pytest.mark.parametrize("level", ["artifacts", "kind", "generation"])
def test_verification_rejects_symlinked_generation_ancestry(
    layout: tuple[Path, Path, Path],
    toolchain: Toolchain,
    level: str,
) -> None:
    _, rs, _ = layout
    public, _ = publish(layout, toolchain)
    artifacts = rs / ".artifacts"
    kind_root = artifacts / "prod"
    generation = public.resolve()
    selected = {
        "artifacts": artifacts,
        "kind": kind_root,
        "generation": generation,
    }[level]
    if level == "generation":
        generation.chmod(0o755)
    outside = rs / f".outside-{level}"
    selected.rename(outside)
    selected.symlink_to(outside, target_is_directory=True)

    assert (
        verify_locked(public, replace(toolchain, features=()), "a" * 64).code
        == EXIT_INVALID
    )


def test_publication_rejects_lexical_path_traversal(
    layout: tuple[Path, Path, Path], toolchain: Toolchain
) -> None:
    _, rs, staging = layout
    (rs / "child").mkdir()
    public = rs / "child" / ".." / "build"

    with pytest.raises(provenance.InvalidError, match="public"):
        publish_generation_atomic(
            staging,
            public,
            manifest_for(staging, toolchain),
        )


def test_existing_generation_with_symlink_manifest_is_a_collision(
    layout: tuple[Path, Path, Path],
    toolchain: Toolchain,
    tmp_path: Path,
) -> None:
    public, manifest = publish(layout, toolchain)
    generation = public.resolve()
    manifest_path = generation / MANIFEST_NAME
    outside = tmp_path / "outside-manifest"
    outside.write_bytes(manifest_path.read_bytes())
    generation.chmod(0o755)
    manifest_path.unlink()
    manifest_path.symlink_to(outside)
    generation.chmod(0o555)

    with pytest.raises(provenance.InvalidError, match="collid"):
        publish_generation_atomic(layout[2], public, manifest)


def test_same_generation_publication_is_idempotent(
    layout: tuple[Path, Path, Path], toolchain: Toolchain
) -> None:
    public, manifest = publish(layout, toolchain)
    inode = (public / MANIFEST_NAME).stat().st_ino
    publish_generation_atomic(layout[2], public, manifest)
    assert (public / MANIFEST_NAME).stat().st_ino == inode


def test_publication_fsyncs_files_and_generation_parents(
    layout: tuple[Path, Path, Path],
    toolchain: Toolchain,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    modes: list[int] = []
    real_fsync = provenance.os.fsync

    def recording_fsync(fd: int) -> None:
        modes.append(provenance.os.fstat(fd).st_mode)
        real_fsync(fd)

    monkeypatch.setattr(provenance.os, "fsync", recording_fsync)
    publish(layout, toolchain)

    assert sum(stat.S_ISREG(mode) for mode in modes) >= len(BUNDLE_MEMBERS) + 1
    assert sum(stat.S_ISDIR(mode) for mode in modes) >= 3


def test_concurrent_publishers_serialize_complete_generations(
    layout: tuple[Path, Path, Path],
    toolchain: Toolchain,
    tmp_path: Path,
) -> None:
    _, rs, staging_a = layout
    staging_b = rs / "staging-b"
    staging_b.mkdir()
    for member in BUNDLE_MEMBERS:
        (staging_b / member).write_bytes(b"B:" + member.encode())
    manifests = (
        manifest_for(staging_a, toolchain, digest="a" * 64),
        manifest_for(staging_b, toolchain, digest="b" * 64),
    )
    start = tmp_path / "publisher-start"
    ready_paths = [tmp_path / f"publisher-{index}-ready" for index in range(2)]
    entered_paths = [tmp_path / f"publisher-{index}-entered" for index in range(2)]
    commands = []
    for staging, manifest, ready, entered in zip(
        (staging_a, staging_b),
        manifests,
        ready_paths,
        entered_paths,
        strict=True,
    ):
        source = (
            "import json,time;"
            "from pathlib import Path;"
            "import artifact_provenance as p;"
            f"ready=Path({str(ready)!r});start=Path({str(start)!r});"
            f"entered=Path({str(entered)!r});"
            "ready.write_text('ready');"
            "\nwhile not start.exists(): time.sleep(.005)\n"
            "def pause(point):\n"
            "    if point=='after_generation':\n"
            "        entered.write_text('entered')\n"
            "        time.sleep(.25)\n"
            "p._failure_point=pause\n"
            f"p.publish_generation_atomic(Path({str(staging)!r}),"
            f"Path({str(rs / 'build')!r}),json.loads({json.dumps(manifest)!r}))"
        )
        commands.append([sys.executable, "-c", source])
    environment = os.environ.copy()
    environment["PYTHONPATH"] = str(TOOLS)
    processes = [
        subprocess.Popen(
            command,
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for command in commands
    ]
    for ready in ready_paths:
        wait_for_path(ready)
    start.write_text("start", encoding="ascii")
    deadline = time.monotonic() + 5
    while not any(path.exists() for path in entered_paths):
        if time.monotonic() >= deadline:
            raise AssertionError("neither publisher reached the locked overlap seam")
        time.sleep(0.005)
    assert all(process.poll() is None for process in processes)
    for process in processes:
        stdout, stderr = process.communicate(timeout=10)
        assert process.returncode == 0, (stdout, stderr)

    generations = rs / ".artifacts/prod"
    assert {
        path.name for path in generations.iterdir() if not path.name.startswith(".")
    } == {manifest["manifest_sha256"] for manifest in manifests}
    active = json.loads((rs / "build" / MANIFEST_NAME).read_bytes())
    assert active in manifests
    assert verify_locked(
        rs / "build",
        Toolchain(
            **{
                **active["toolchain"],
                "features": tuple(active["toolchain"]["features"]),
            }
        ),
        active["input_digest"],
    ).ok


def test_lock_aware_reader_and_publisher_see_only_complete_generations(
    layout: tuple[Path, Path, Path],
    toolchain: Toolchain,
    tmp_path: Path,
) -> None:
    root, rs, staging = layout
    public, _ = publish(layout, toolchain)
    old_bytes = (public / BUNDLE_MEMBERS[0]).read_bytes()
    (staging / BUNDLE_MEMBERS[0]).write_bytes(b"new complete generation")
    manifest = manifest_for(staging, toolchain)
    ready = tmp_path / "reader-ready"
    result = tmp_path / "reader-result"
    reader_source = "\n".join(
        [
            "from pathlib import Path",
            "import time",
            "from artifact_provenance import shared_bundle",
            f"root=Path({str(root)!r})",
            "with shared_bundle(root,'production') as bundle:",
            f"    first=(bundle/{BUNDLE_MEMBERS[0]!r}).read_bytes()",
            f"    Path({str(ready)!r}).write_text('ready')",
            "    time.sleep(.3)",
            f"    second=(bundle/{BUNDLE_MEMBERS[0]!r}).read_bytes()",
            f"    Path({str(result)!r}).write_bytes(first+b'\\0'+second)",
        ]
    )
    publisher_source = (
        "import json;"
        "from pathlib import Path;"
        "from artifact_provenance import publish_generation_atomic;"
        f"publish_generation_atomic(Path({str(staging)!r}),"
        f"Path({str(public)!r}),json.loads({json.dumps(manifest)!r}))"
    )
    environment = os.environ.copy()
    environment["PYTHONPATH"] = str(TOOLS)
    reader = subprocess.Popen(
        [sys.executable, "-c", reader_source],
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    publisher: subprocess.Popen[str] | None = None
    try:
        wait_for_path(ready)
        publisher = subprocess.Popen(
            [sys.executable, "-c", publisher_source],
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        time.sleep(0.05)
        assert publisher.poll() is None
        reader_stdout, reader_stderr = reader.communicate(timeout=5)
        assert reader.returncode == 0, (reader_stdout, reader_stderr)
        publisher_stdout, publisher_stderr = publisher.communicate(timeout=5)
        assert publisher.returncode == 0, (publisher_stdout, publisher_stderr)
    finally:
        reader.kill()
        reader.wait()
        if publisher is not None:
            publisher.kill()
            publisher.wait()
    first, second = result.read_bytes().split(b"\0", 1)
    new_bytes = (public / BUNDLE_MEMBERS[0]).read_bytes()
    assert first == second == old_bytes
    assert new_bytes == b"new complete generation"
    with shared_bundle(root, "production") as bundle:
        assert (bundle / BUNDLE_MEMBERS[0]).read_bytes() == new_bytes


def test_reader_observes_old_or_new_never_absent_during_swap(
    layout: tuple[Path, Path, Path],
    toolchain: Toolchain,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, _, staging = layout
    public, _ = publish(layout, toolchain)
    old = (public / BUNDLE_MEMBERS[0]).read_bytes()
    (staging / BUNDLE_MEMBERS[0]).write_bytes(b"new generation")
    manifest = manifest_for(staging, toolchain)
    observed: list[bytes] = []
    original = provenance._failure_point

    def observe(point: str) -> None:
        if point == "after_link_swap":
            observed.append((public / BUNDLE_MEMBERS[0]).read_bytes())
        original(point)

    monkeypatch.setattr(provenance, "_failure_point", observe)
    publish_generation_atomic(staging, public, manifest)
    new = (public / BUNDLE_MEMBERS[0]).read_bytes()
    assert {old, *observed, new} == {old, new}
    with shared_bundle(root, "production") as held:
        assert held == public
        assert held.exists()


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (provenance.MissingError("missing"), EXIT_MISSING),
        (provenance.StaleError("stale"), EXIT_STALE),
        (provenance.InvalidError("invalid"), EXIT_INVALID),
        (OSError("boom"), EXIT_INTERNAL),
    ],
)
def test_cli_boundary_preserves_exit_contract(
    exc: Exception,
    expected: int,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def injected(_root: Path, _kind: str, _argv: list[str]) -> None:
        raise exc

    assert (
        provenance.main(
            ["exec", "--kind", "production", "--", "true"],
            exec_one=injected,
        )
        == expected
    )
    assert capsys.readouterr().err


def test_cli_rejects_empty_commands_and_duplicate_kinds() -> None:
    assert provenance.main(["exec", "--kind", "production"]) == EXIT_INVALID
    assert (
        provenance.main(
            [
                "exec-many",
                "--kind",
                "production",
                "--kind",
                "production",
                "--",
                "true",
            ]
        )
        == EXIT_INVALID
    )


def test_cli_classifies_missing_manifest_as_missing(
    layout: tuple[Path, Path, Path],
    toolchain: Toolchain,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, _, _ = layout
    public, _ = publish(layout, toolchain)
    generation = writable_generation(public)
    (public / MANIFEST_NAME).unlink()
    reseal_generation(generation)
    monkeypatch.setattr(provenance, "_current_input_digest", lambda _root: "a" * 64)
    monkeypatch.setattr(
        provenance,
        "_current_toolchain",
        lambda _root, _kind: replace(toolchain, features=()),
    )

    assert (
        provenance.main(
            [
                "--repo-root",
                str(root),
                "exec",
                "--kind",
                "production",
                "--",
                "true",
            ]
        )
        == EXIT_MISSING
    )


@pytest.mark.parametrize("kind", ["production", "qemu-test"])
def test_current_toolchain_runs_kind_specific_snapshot_check(
    layout: tuple[Path, Path, Path],
    toolchain: Toolchain,
    kind: str,
) -> None:
    root, rs, _ = layout
    checker = rs / "tools/build_image.sh"
    checker.parent.mkdir()
    checker.write_text("#!/bin/sh\n", encoding="utf-8")
    checker.chmod(0o755)
    calls: list[tuple[list[str], dict]] = []

    expected = replace(toolchain, features=()) if kind == "production" else toolchain

    def kind_runner(
        argv: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(
            argv,
            0,
            stdout=canonical_toolchain_json(expected),
            stderr="",
        )

    assert provenance._current_toolchain(root, kind, runner=kind_runner) == expected
    assert calls == [
        (
            [str(checker), "--check", "--kind", kind],
            {
                "cwd": root,
                "timeout": provenance.CHECK_TIMEOUT_SECONDS,
                "max_output": provenance.MAX_CHECK_OUTPUT_BYTES,
            },
        )
    ]


def test_current_toolchain_rejects_oversize_checker_output(
    layout: tuple[Path, Path, Path],
) -> None:
    root, rs, _ = layout
    checker = rs / "tools/build_image.sh"
    checker.parent.mkdir()
    checker.write_text("#!/bin/sh\n", encoding="utf-8")
    checker.chmod(0o755)

    def runner(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            argv,
            0,
            stdout="x" * (provenance.MAX_CHECK_OUTPUT_BYTES + 1),
            stderr="",
        )

    with pytest.raises(provenance.InvalidError, match="size limit"):
        provenance._current_toolchain(root, "production", runner=runner)


def test_bounded_checker_stops_real_process_at_output_limit(
    layout: tuple[Path, Path, Path],
) -> None:
    root, rs, _ = layout
    checker = rs / "tools/build_image.sh"
    checker.parent.mkdir()
    checker.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\n"
        f"sys.stdout.write('x' * {provenance.MAX_CHECK_OUTPUT_BYTES + 1})\n",
        encoding="utf-8",
    )
    checker.chmod(0o755)

    with pytest.raises(provenance.InvalidError, match="size limit"):
        provenance._current_toolchain(root, "production")


def test_current_toolchain_timeout_terminates_and_reaps_checker_group(
    layout: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    root, rs, _ = layout
    pid_path = tmp_path / "checker.pid"
    checker = rs / "tools/build_image.sh"
    checker.parent.mkdir()
    checker.write_text(
        f"#!/bin/sh\necho $$ > {str(pid_path)!r}\nsleep 30\n",
        encoding="utf-8",
    )
    checker.chmod(0o755)
    monkeypatch.setattr(provenance, "CHECK_TIMEOUT_SECONDS", 0.05)

    with pytest.raises(provenance.InternalError, match="timed out"):
        provenance._current_toolchain(root, "production")
    wait_for_path(pid_path)
    pid = int(pid_path.read_text(encoding="ascii"))
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_checker_closing_outputs_cannot_escape_remaining_deadline(
    layout: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    root, rs, _ = layout
    pid_path = tmp_path / "closed-output-checker.pid"
    child_pid_path = tmp_path / "closed-output-checker-child.pid"
    checker = rs / "tools/build_image.sh"
    checker.parent.mkdir()
    checker.write_text(
        f"#!/bin/sh\n"
        f"echo $$ > {str(pid_path)!r}\n"
        "exec 1>&-\n"
        "exec 2>&-\n"
        "sleep .4 &\n"
        f"echo $! > {str(child_pid_path)!r}\n"
        "wait\n",
        encoding="utf-8",
    )
    checker.chmod(0o755)
    monkeypatch.setattr(provenance, "CHECK_TIMEOUT_SECONDS", 0.05)
    started = time.monotonic()

    with pytest.raises(provenance.InternalError, match="timed out"):
        provenance._current_toolchain(root, "production")

    elapsed = time.monotonic() - started
    assert elapsed < 0.3
    wait_for_path(pid_path)
    pid = int(pid_path.read_text(encoding="ascii"))
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    wait_for_path(child_pid_path)
    child_pid = int(child_pid_path.read_text(encoding="ascii"))
    deadline = time.monotonic() + 2
    while True:
        try:
            os.kill(child_pid, 0)
        except ProcessLookupError:
            break
        if time.monotonic() >= deadline:
            raise AssertionError("checker child process group member was not reaped")
        time.sleep(0.01)


@pytest.mark.parametrize(
    ("mode", "error"),
    [
        ("missing", provenance.InvalidError),
        ("nonexecutable", provenance.InvalidError),
        ("noncanonical", provenance.InvalidError),
        ("malformed", provenance.InvalidError),
        ("policy", provenance.InvalidError),
        ("failed", provenance.InvalidError),
        ("runner_error", provenance.InternalError),
    ],
)
def test_current_toolchain_error_classification(
    layout: tuple[Path, Path, Path],
    toolchain: Toolchain,
    mode: str,
    error: type[Exception],
) -> None:
    root, rs, _ = layout
    checker = rs / "tools/build_image.sh"
    if mode != "missing":
        checker.parent.mkdir()
        checker.write_text("#!/bin/sh\n", encoding="utf-8")
        checker.chmod(0o644 if mode == "nonexecutable" else 0o755)

    def runner(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if mode == "runner_error":
            raise OSError("exec failed")
        output = canonical_toolchain_json(toolchain)
        if mode == "noncanonical":
            output = json.dumps(json.loads(output), indent=2) + "\n"
        elif mode == "malformed":
            output = "{"
        elif mode == "policy":
            value = json.loads(output)
            value["features"] = ["NOT-CANONICAL"]
            output = json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n"
        return subprocess.CompletedProcess(
            argv,
            7 if mode == "failed" else 0,
            stdout=output,
            stderr="check failed",
        )

    with pytest.raises(error):
        provenance._current_toolchain(root, "production", runner=runner)


def test_verify_cli_uses_live_digest_and_current_toolchain(
    layout: tuple[Path, Path, Path],
    toolchain: Toolchain,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, _, _ = layout
    public, _ = publish(layout, toolchain)
    expected = replace(toolchain, features=())
    calls: list[Path] = []
    monkeypatch.setattr(
        provenance,
        "_current_toolchain",
        lambda actual, actual_kind: (
            expected if actual == root and actual_kind == "production" else None
        ),
    )

    def digest(actual: Path) -> str:
        calls.append(actual)
        return "a" * 64

    monkeypatch.setattr(provenance, "_current_input_digest", digest)
    assert (
        provenance.main(
            [
                "--repo-root",
                str(root),
                "verify",
                "--kind",
                "production",
                str(public),
            ]
        )
        == 0
    )
    assert calls == [root]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("image_id", "sha256:" + "9" * 64),
        ("recipe_sha256", "8" * 64),
        ("image_tag", "other:tag"),
        ("idf_commit", "7" * 40),
        ("rustc_verbose", "rustc current-other"),
        ("target", "other-target"),
        ("linker_version", "other linker"),
        ("esptool_version", "other esptool"),
        ("component_lock_sha256", "6" * 64),
        ("profile", "debug"),
        ("features", ("other",)),
    ],
)
def test_verify_cli_rejects_each_changed_current_toolchain_fact(
    layout: tuple[Path, Path, Path],
    toolchain: Toolchain,
    monkeypatch: pytest.MonkeyPatch,
    field: str,
    value: object,
) -> None:
    root, _, _ = layout
    public, _ = publish(layout, toolchain)
    current = replace(replace(toolchain, features=()), **{field: value})
    monkeypatch.setattr(provenance, "_current_toolchain", lambda _root, _kind: current)
    monkeypatch.setattr(provenance, "_current_input_digest", lambda _root: "a" * 64)

    assert (
        provenance.main(
            [
                "--repo-root",
                str(root),
                "verify",
                "--kind",
                "production",
                str(public),
            ]
        )
        == EXIT_INVALID
    )


def test_verify_cli_rejects_changed_live_source_digest(
    layout: tuple[Path, Path, Path],
    toolchain: Toolchain,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, _, _ = layout
    public, _ = publish(layout, toolchain)
    monkeypatch.setattr(
        provenance,
        "_current_toolchain",
        lambda _root, _kind: replace(toolchain, features=()),
    )
    monkeypatch.setattr(provenance, "_current_input_digest", lambda _root: "b" * 64)

    assert (
        provenance.main(
            [
                "--repo-root",
                str(root),
                "verify",
                "--kind",
                "production",
                str(public),
            ]
        )
        == EXIT_STALE
    )


def test_module_compiles_as_standalone_cli() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "py_compile", str(MODULE)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert result.returncode == 0, result.stderr
