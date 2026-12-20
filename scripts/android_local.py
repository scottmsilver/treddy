#!/usr/bin/env python3
"""Own a dedicated local Android emulator without touching physical devices."""
from __future__ import annotations

import argparse
import fcntl
import math
import os
import re
import shlex
import signal
import socket
import subprocess
import sys
import shutil
import tempfile
import time
import zipfile
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

AVD = "treddy_local_test"
# The uiTest build's own identity (applicationIdSuffix ".uitest"): never the real-capable app.
PACKAGE = "com.precor.treadmill.uitest"
TEST_PACKAGE = f"{PACKAGE}.test"
TEST_RUNNER = f"{TEST_PACKAGE}/androidx.test.runner.AndroidJUnitRunner"
# Earlier runs installed the real-capable app under its own id; it can reach the Pi bridge.
REAL_CAPABLE_PACKAGES = ("com.precor.treadmill", "com.precor.treadmill.test")
MAIN_ACTIVITY = f"{PACKAGE}/com.precor.treadmill.MainActivity"
CACHE = Path.home() / ".cache" / "treddy-android"
TIMEOUT = 90.0
PROFILES = {"fast": ("1280x800", "160"), "full": ("2560x1600", "320")}
# Only the uiTest build carries this asset, and only the uiTest build binds the fake board in
# place of the real BLE and Pi-bridge ports. An app APK without it could drive a real belt.
FAKE_BOARD_MARKER = "assets/fake_board.txt"


@dataclass(frozen=True)
class Config:
    sdk_root: Path
    vgl_root: Path
    port: int
    profile: str = "fast"


def config_from_env(port: int, profile: str = "fast") -> Config:
    if port < 5554 or port > 5682 or port % 2:
        raise ValueError("port must be even and between 5554 and 5682")
    if profile not in PROFILES:
        raise ValueError("profile must be fast or full")
    sdk = os.environ.get("ANDROID_SDK_ROOT") or os.environ.get("ANDROID_HOME")
    vgl = os.environ.get("TREDDY_VIRTUALGL_ROOT")
    return Config(Path(sdk) if sdk else Path.home() / "Android" / "Sdk",
                  Path(vgl) if vgl else Path.home() / ".local/share/treddy/virtualgl-3.1.5",
                  port, profile)


def repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def adb_path(config: Config) -> Path:
    return config.sdk_root / "platform-tools" / "adb"


def serial(port: int) -> str:
    return f"emulator-{port}"


def emulator_command(config: Config) -> tuple[dict[str, str], list[str]]:
    display, _density = PROFILES[config.profile]
    emulator = config.sdk_root / "emulator"
    env = {"ANDROID_EGL_ON_EGL": "1", "ANDROID_EMU_HEADLESS": "1",
           "ANDROID_EMULATOR_LAUNCHER_DIR": str(emulator)}
    return env, [str(config.vgl_root / "opt/VirtualGL/bin/vglrun"), "-ld",
                 f"{config.vgl_root}/usr/lib:{emulator}/lib64", "-d", "egl0",
                 str(emulator / "qemu/linux-x86_64/qemu-system-x86_64-headless"),
                 "-avd", AVD, "-no-window", "-no-audio", "-no-snapshot", "-gpu", "host",
                 "-port", str(config.port), "-cores", "4", "-memory", "4096", "-accel", "on",
                 "-skin", display]


@contextmanager
def file_lock(path: Path, timeout: float):
    """Take an on-disk flock; never unlink lockfiles, as that splits domains."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+")
    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"timed out waiting for lock {path}")
                time.sleep(min(.05, max(0, deadline - time.monotonic())))
        yield
    finally:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()


def lifecycle_lock(port: int) -> Path:
    return CACHE / f"emulator-{port}.lock"


def avd_owner_lock() -> Path:
    return CACHE / "avd-owner.lock"


def job_lock() -> Path:
    return CACHE / "job.lock"


def stop_owned(child: subprocess.Popen, timeout: float = 10.0) -> None:
    if child.poll() is not None:
        child.wait(timeout=0)
        return
    child.terminate()
    try:
        child.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait(timeout=timeout)


def check_port_free(port: int) -> None:
    with socket.socket() as probe:
        probe.settimeout(.2)
        if probe.connect_ex(("127.0.0.1", port)) == 0:
            raise RuntimeError(f"emulator port {port} already has an owner")


def check_emulator_ports_free(port: int) -> None:
    check_port_free(port)
    check_port_free(port + 1)


def run(argv: list[str], timeout: float = TIMEOUT, **kwargs) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(argv, check=True, timeout=timeout, **kwargs)
    except subprocess.TimeoutExpired as error:
        raise TimeoutError(f"timed out: {' '.join(argv[:4])}") from error


def adb(adb_executable: str | Path, port: int, *args: str, timeout: float = TIMEOUT,
        input: bytes | None = None) -> subprocess.CompletedProcess:
    return run([str(adb_executable), "-s", serial(port), *args], timeout=timeout,
               input=input, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)


def avd_name_from_output(output: bytes) -> str:
    lines = [line.strip() for line in output.decode(errors="replace").splitlines() if line.strip()]
    return "\n".join(line for line in lines if line != "OK")


def require_avd_name(port: int, name: str) -> None:
    if name != AVD:
        raise RuntimeError(f"refusing {serial(port)}: expected AVD {AVD!r}, got {name!r}")


def verify_device(adb_executable: str | Path, port: int, timeout: float = TIMEOUT,
                  owner: subprocess.Popen | None = None) -> None:
    deadline = time.monotonic() + timeout
    while True:
        try:
            name = avd_name_from_output(adb(adb_executable, port, "emu", "avd", "name",
                                             timeout=min(10, max(.1, deadline - time.monotonic()))).stdout)
            break
        except subprocess.CalledProcessError:
            if owner is not None and owner.poll() is not None:
                raise RuntimeError("owned emulator exited before adb became ready")
            if time.monotonic() >= deadline:
                raise TimeoutError("adb did not become ready before deadline")
            time.sleep(.5)
    require_avd_name(port, name)
    while True:
        if owner is not None and owner.poll() is not None:
            raise RuntimeError("owned emulator exited before boot completed")
        try:
            boot = adb(adb_executable, port, "shell", "getprop", "sys.boot_completed",
                       timeout=min(10, max(.1, deadline - time.monotonic()))).stdout.strip()
        except subprocess.CalledProcessError:
            boot = b""
        if boot == b"1":
            break
        if time.monotonic() >= deadline:
            raise TimeoutError("emulator did not boot before deadline")
        time.sleep(1)
    renderer = adb(adb_executable, port, "shell", "dumpsys", "SurfaceFlinger", timeout=timeout).stdout.decode(errors="replace")
    lowered = renderer.lower()
    if "nvidia" not in lowered or any(bad in lowered for bad in ("llvmpipe", "swiftshader", "software renderer")):
        raise RuntimeError("SurfaceFlinger did not report NVIDIA hardware rendering")


def require_lifecycle_owner(port: int) -> None:
    try:
        with file_lock(lifecycle_lock(port), 0):
            pass
    except TimeoutError:
        return
    raise RuntimeError("no managed start process owns this emulator; refusing external device")


def varint(value: int) -> bytes:
    result = bytearray()
    while value > 127:
        result.append((value & 127) | 128)
        value >>= 7
    result.append(value)
    return bytes(result)


def field(tag: int, payload: bytes) -> bytes:
    return varint(tag) + varint(len(payload)) + payload


def preference_entry(key: str, value: str | bool) -> bytes:
    key_bytes = key.encode()
    encoded_value = field(42, value.encode()) if isinstance(value, str) else varint(8) + varint(int(value))
    return field(10, key_bytes) + field(18, encoded_value)


def preferences_bytes() -> bytes:
    values = (("voice_input_enabled", False), ("microphone_permission_requested", True))
    return b"".join(field(10, preference_entry(key, value)) for key, value in values)


def set_preferences(adb_executable: str | Path, port: int, payload: bytes, timeout: float = TIMEOUT) -> None:
    target = "files/datastore/server_prefs.preferences_pb"
    write = f"mkdir -p files/datastore && cat > {target}"
    command = f"run-as {PACKAGE} sh -c {shlex.quote(write)}"
    adb(adb_executable, port, "shell", command, timeout=timeout, input=payload)
    readback = adb(adb_executable, port, "exec-out", "run-as", PACKAGE, "cat", target, timeout=timeout).stdout
    if readback != payload:
        raise RuntimeError("DataStore preferences readback did not match bytes written")


@dataclass(frozen=True)
class Manifest:
    package: str
    instrumentation_targets: tuple[str, ...]


_ANDROID_NS = "http://schemas.android.com/apk/res/android"
_PACKAGE_NAME = r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)*"
# A line declares an attribute if the name, an optional resource id and '=' appear anywhere
# in it. Namespace URIs may contain ':' and '=', so the line is not split; over-counting
# can only refuse an APK, never accept one.
_DECLARES_PACKAGE = re.compile(r"package(?:\(0x[0-9a-fA-F]+\))?=")
_DECLARES_TARGET_PACKAGE = re.compile(r"targetPackage(?:\(0x[0-9a-fA-F]+\))?=")
_STRING_VALUE = rf'="({_PACKAGE_NAME})"(?: \(Raw: "([^"]*)"\))?$'
_MANIFEST_PACKAGE = re.compile(r"^A: package" + _STRING_VALUE)
_TARGET_PACKAGE = re.compile(rf"^A: {re.escape(_ANDROID_NS)}:targetPackage\(0x01010021\)" + _STRING_VALUE)
_BADGING_PACKAGE = re.compile(rf"^package: name='({_PACKAGE_NAME})'(?: |$)")


def _single_string(pattern: re.Pattern, line: str, what: str) -> str:
    """The value of the one allowed form of an attribute; its raw value, if shown, must match."""
    match = pattern.match(line)
    if not match:
        raise RuntimeError(f"{what} is not in its one allowed form: {line!r}")
    if match.group(2) is not None and match.group(2) != match.group(1):
        raise RuntimeError(f"{what} decoded and raw values differ: {line!r}")
    return match.group(1)


def parse_manifest_dump(text: str) -> Manifest:
    """Read `aapt2 dump xmltree` output strictly; anything ambiguous or unparsed is refused.

    The single root <manifest> must carry exactly one line declaring `package` (any
    namespace text or resource id counts), and it must be the plain unqualified one.
    Each <instrumentation>, directly under <manifest>, must carry exactly one line
    declaring `targetPackage`, and it must be android:targetPackage. Shown raw values must
    equal decoded ones, and all instrumentations must name the same target."""
    stack: list[tuple[int, str]] = []
    packages: list[str] = []
    manifests = 0
    instrumentations: list[list[str]] = []
    for line in text.splitlines():
        stripped = line.lstrip()
        indent = len(line) - len(stripped)
        while stack and stack[-1][0] >= indent:
            stack.pop()
        if stripped.startswith("E: "):
            name = stripped[3:].split(" ", 1)[0]
            stack.append((indent, name))
            path = [n for _, n in stack]
            if name == "manifest":
                manifests += 1
                if manifests > 1 or path != ["manifest"]:
                    raise RuntimeError("manifest dump has more than one <manifest> element")
            elif name == "instrumentation":
                if path != ["manifest", "instrumentation"]:
                    raise RuntimeError("instrumentation declared outside the root <manifest>")
                instrumentations.append([])
            continue
        if not stripped.startswith("A: ") or not stack:
            continue
        path = [n for _, n in stack]
        if path not in (["manifest"], ["manifest", "instrumentation"]):
            continue
        if "=" not in stripped:
            raise RuntimeError(f"attribute line could not be read: {stripped!r}")
        if path == ["manifest"] and _DECLARES_PACKAGE.search(stripped):
            packages.append(_single_string(_MANIFEST_PACKAGE, stripped, "manifest package"))
        elif path == ["manifest", "instrumentation"] and _DECLARES_TARGET_PACKAGE.search(stripped):
            instrumentations[-1].append(_single_string(_TARGET_PACKAGE, stripped, "instrumentation targetPackage"))
    if manifests != 1:
        raise RuntimeError("manifest dump has no <manifest> element")
    if len(packages) != 1:
        raise RuntimeError(f"manifest must declare exactly one package attribute, found {len(packages)}")
    for declared in instrumentations:
        if len(declared) != 1:
            raise RuntimeError(f"instrumentation must declare exactly one targetPackage, found {len(declared)}")
    targets = tuple(sorted({declared[0] for declared in instrumentations}))
    if len(targets) > 1:
        raise RuntimeError(f"instrumentation declarations disagree on their target: {', '.join(targets)}")
    return Manifest(packages[0], targets)


def parse_badging_package(text: str) -> str:
    """The package from `aapt2 dump badging` (`package: name='...'`): exactly one, or refuse."""
    lines = [line for line in text.splitlines() if line.startswith("package:")]
    if len(lines) != 1:
        raise RuntimeError(f"badging must have exactly one package line, found {len(lines)}")
    match = _BADGING_PACKAGE.match(lines[0])
    if not match:
        raise RuntimeError(f"badging package line could not be parsed: {lines[0]!r}")
    return match.group(1)


def aapt2_path(adb_executable: str | Path) -> Path:
    # adb_path() is <sdk>/platform-tools/adb; do not resolve symlinks out of the SDK.
    build_tools = Path(adb_executable).absolute().parents[1] / "build-tools"
    found = sorted((p for p in build_tools.glob("*/aapt2") if p.is_file()),
                   key=lambda p: [int(x) if x.isdigit() else 0 for x in p.parent.name.split(".")])
    if not found:
        raise FileNotFoundError(f"aapt2 not found under {build_tools}")
    return found[-1]


def read_manifest(apk: Path, adb_executable: str | Path) -> Manifest:
    """Package from badging and from the manifest tree must agree; targets from the tree."""
    aapt2 = str(aapt2_path(adb_executable))
    try:
        badging = run([aapt2, "dump", "badging", str(apk)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        tree = run([aapt2, "dump", "xmltree", "--file", "AndroidManifest.xml", str(apk)],
                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    except subprocess.CalledProcessError as error:
        raise RuntimeError(f"refusing {apk.name}: aapt2 could not read its manifest") from error
    try:
        package = parse_badging_package(badging.stdout.decode(errors="replace"))
        manifest = parse_manifest_dump(tree.stdout.decode(errors="replace"))
    except RuntimeError as error:
        raise RuntimeError(f"refusing {apk.name}: {error}") from error
    if manifest.package != package:
        raise RuntimeError(f"refusing {apk.name}: badging package {package} and manifest package "
                           f"{manifest.package} disagree")
    return manifest


def has_fake_board_marker(apk: Path) -> bool:
    try:
        with zipfile.ZipFile(apk) as archive:
            return FAKE_BOARD_MARKER in archive.namelist()
    except (OSError, zipfile.BadZipFile):
        return False


def validate_app(apk: Path, adb_executable: str | Path) -> None:
    """The app slot takes only the uiTest build: its identity, its fake-board marker, no instrumentation."""
    if not has_fake_board_marker(apk):
        raise RuntimeError(f"refusing app APK: not a uiTest build with the fake board ({FAKE_BOARD_MARKER} missing)")
    manifest = read_manifest(apk, adb_executable)
    if manifest.package != PACKAGE or manifest.instrumentation_targets:
        raise RuntimeError(f"refusing app APK: {manifest.package!r} is not the uiTest app {PACKAGE!r}")


def validate_test(apk: Path, adb_executable: str | Path) -> None:
    """The test slot takes only the uiTest instrumentation APK, which targets the uiTest app."""
    manifest = read_manifest(apk, adb_executable)
    if (manifest.package != TEST_PACKAGE or not manifest.instrumentation_targets
            or any(target != PACKAGE for target in manifest.instrumentation_targets)
            or has_fake_board_marker(apk)):
        raise RuntimeError(f"refusing test APK: {manifest.package!r} targeting {list(manifest.instrumentation_targets)} "
                           f"is not the instrumentation APK {TEST_PACKAGE!r} for {PACKAGE!r}")


def remove_real_capable_packages(adb_executable: str | Path, port: int, timeout: float) -> list[str]:
    """Uninstall the real-capable app and its tests from the dedicated test AVD, and only from it."""
    name = avd_name_from_output(adb(adb_executable, port, "emu", "avd", "name", timeout=timeout).stdout)
    require_avd_name(port, name)
    listed = adb(adb_executable, port, "shell", "pm", "list", "packages", timeout=timeout).stdout.decode(errors="replace")
    installed = {line.strip().removeprefix("package:") for line in listed.splitlines()}
    removed = [package for package in REAL_CAPABLE_PACKAGES if package in installed]
    for package in removed:
        adb(adb_executable, port, "uninstall", package, timeout=timeout)
    return removed


def install_and_prepare(adb_executable: str | Path, port: int, app: Path, test: Path | None,
                        timeout: float) -> None:
    """Copy both APKs somewhere private, validate the copies, and install exactly those copies.

    Nothing is installed unless every APK passes, and a file swapped at its original path after
    validation is never the one installed.
    """
    for apk in (app, test):
        if apk is not None and not apk.is_file():
            raise FileNotFoundError(f"APK not found: {apk}")
    with tempfile.TemporaryDirectory(prefix="treddy-apk-") as stage:  # mode 0700
        staged_app = Path(stage) / "app.apk"
        shutil.copyfile(app, staged_app)
        staged_test = None
        if test is not None:
            staged_test = Path(stage) / "test.apk"
            shutil.copyfile(test, staged_test)
        validate_app(staged_app, adb_executable)
        if staged_test is not None:
            validate_test(staged_test, adb_executable)
        remove_real_capable_packages(adb_executable, port, timeout)
        for apk in (staged_app, staged_test):
            if apk is not None:
                adb(adb_executable, port, "install", "-r", str(apk), timeout=timeout)
    adb(adb_executable, port, "shell", "am", "force-stop", PACKAGE, timeout=timeout)
    set_preferences(adb_executable, port, preferences_bytes(), timeout)


def parse_instrumentation(output: str) -> int:
    failure_summary = (r"^(?:FAILURES!!!|INSTRUMENTATION_(?:STATUS|RESULT): "
                       r"(?:Error|shortMsg|longMsg|stack)=|INSTRUMENTATION_ABORTED|Process crashed)")
    if re.search(failure_summary, output, re.IGNORECASE | re.MULTILINE):
        raise RuntimeError("instrumentation reported failure")
    match = re.search(r"^OK \((\d+) tests?\)$", output, re.MULTILINE)
    if not match or int(match.group(1)) == 0 or not re.search(r"^INSTRUMENTATION_CODE: -1$", output, re.MULTILINE):
        raise RuntimeError("instrumentation did not report successful test completion")
    return int(match.group(1))


def force_stop(adb_executable: str | Path, port: int, timeout: float) -> None:
    adb(adb_executable, port, "shell", "am", "force-stop", PACKAGE, timeout=timeout)


def apply_display_profile(adb_executable: str | Path, config: Config, timeout: float) -> None:
    """Clear persistent geometry overrides, then set and prove the requested density."""
    display, density = PROFILES[config.profile]
    adb(adb_executable, config.port, "shell", "wm", "size", "reset", timeout=timeout)
    adb(adb_executable, config.port, "shell", "wm", "density", density, timeout=timeout)
    size = adb(adb_executable, config.port, "shell", "wm", "size", timeout=timeout).stdout.decode(errors="replace").lower()
    actual_density = adb(adb_executable, config.port, "shell", "wm", "density", timeout=timeout).stdout.decode(errors="replace").lower()
    override = re.search(r"override density:\s*(\d+)", actual_density)
    physical = re.search(r"physical density:\s*(\d+)", actual_density)
    effective_density = override.group(1) if override else physical.group(1) if physical else None
    if "override size" in size or f"physical size: {display}" not in size or effective_density != density:
        raise RuntimeError(f"display profile {config.profile} did not apply cleanly")


def defaults() -> tuple[Path, Path]:
    build = repo_root() / "kotlin/app/build/outputs/apk"
    return build / "uiTest/app-uiTest.apk", build / "androidTest/uiTest/app-uiTest-androidTest.apk"


def execute_test(config: Config, app: Path, test: Path, test_class: str | None, timeout: float) -> int:
    adb_executable = adb_path(config)
    with file_lock(job_lock(), timeout):
        require_lifecycle_owner(config.port)
        verify_device(adb_executable, config.port, timeout)
        try:
            install_and_prepare(adb_executable, config.port, app, test, timeout)
            command = ["shell", "am", "instrument", "-w", "-r"]
            if test_class:
                command += ["-e", "class", test_class]
            result = adb(adb_executable, config.port, *command, TEST_RUNNER, timeout=timeout)
            output = result.stdout.decode(errors="replace")
            print(output, end="" if output.endswith("\n") else "\n")
            return parse_instrumentation(output)
        finally:
            force_stop(adb_executable, config.port, timeout)


def execute_view(config: Config, app: Path, timeout: float) -> None:
    adb_executable = adb_path(config)
    with file_lock(job_lock(), timeout):
        require_lifecycle_owner(config.port)
        verify_device(adb_executable, config.port, timeout)
        try:
            install_and_prepare(adb_executable, config.port, app, None, timeout)
            adb(adb_executable, config.port, "shell", "am", "start", "-n", MAIN_ACTIVITY, timeout=timeout)
            print(f"view ready: {serial(config.port)} backend=fake board (uiTest build)")
            while True:
                adb(adb_executable, config.port, "get-state", timeout=min(10, timeout))
                time.sleep(1)
        finally:
            force_stop(adb_executable, config.port, timeout)


def execute_start(config: Config, timeout: float) -> None:
    with file_lock(avd_owner_lock(), timeout), ExitStack() as lifetime:
        child = None
        try:
            with file_lock(job_lock(), timeout):
                lifetime.enter_context(file_lock(lifecycle_lock(config.port), timeout))
                check_emulator_ports_free(config.port)
                env, command = emulator_command(config)
                child = subprocess.Popen(command, env=os.environ | env)
                verify_device(adb_path(config), config.port, timeout, owner=child)
                apply_display_profile(adb_path(config), config, timeout)
                print(f"emulator ready: {serial(config.port)} profile={config.profile}")
            while child.poll() is None:
                time.sleep(.5)
        finally:
            if child is not None:
                stop_owned(child)


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description=__doc__)
    sub = result.add_subparsers(dest="command", required=True)
    start = sub.add_parser("start")
    start.add_argument("--port", type=int, default=5582)
    start.add_argument("--profile", choices=PROFILES, default="fast")
    for name in ("test", "view"):
        command = sub.add_parser(name)
        command.add_argument("--port", type=int, default=5582)
        command.add_argument("--app-apk", type=Path)
        command.add_argument("--timeout", type=float, default=TIMEOUT)
        if name == "test":
            command.add_argument("--test-apk", type=Path)
            command.add_argument("--class", dest="test_class")
    return result


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    old_term = signal.getsignal(signal.SIGTERM)
    def interrupt(_signum, _frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, interrupt)
    try:
        if hasattr(args, "timeout") and (not math.isfinite(args.timeout) or args.timeout <= 0):
            parser().error("--timeout must be a positive finite number")
        config = config_from_env(args.port, getattr(args, "profile", "fast"))
        if args.command == "start":
            execute_start(config, TIMEOUT)
            return 0
        default_app, default_test = defaults()
        if args.command == "test":
            count = execute_test(config, args.app_apk or default_app, args.test_apk or default_test,
                                 args.test_class, args.timeout)
            print(f"instrumentation passed: {count} tests")
        else:
            execute_view(config, args.app_apk or default_app, args.timeout)
        return 0
    except KeyboardInterrupt:
        return 130
    finally:
        signal.signal(signal.SIGTERM, old_term)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (RuntimeError, TimeoutError, FileNotFoundError, subprocess.CalledProcessError) as error:
        print(f"android_local: {error}", file=sys.stderr)
        raise SystemExit(2)
