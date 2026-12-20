# Local Android testing

Use one warm emulator for device work and build in parallel in separate
worktrees. This workflow targets **only** the dedicated `treddy_local_test` AVD;
it is not a physical-tablet deployment tool.

## One-time setup (Linux x86_64 / NVIDIA)

Requirements: working `/dev/kvm`, Android SDK emulator and API 35 Google APIs
x86_64 image, Python 3, and a usable X
display (the NVIDIA EGL route works through this machine's VNC display).
No cloud subscription or system driver changes are required.

VirtualGL is extracted into a user-owned directory, not installed system-wide.
The verified release is [VirtualGL 3.1.5](https://github.com/VirtualGL/virtualgl/releases/tag/3.1.5).
Download `virtualgl_3.1.5_amd64.deb` from that release into a temporary directory.
Verify its SHA256 before extracting:

```text
df3f7788ce41b182a47c0d298e5cd6d2d63579522cb41825970b7726e825485e
```

```bash
sha256sum /absolute/path/virtualgl_3.1.5_amd64.deb
# Choose a NEW destination; don't overwrite an existing installation.
dpkg-deb -x /absolute/path/virtualgl_3.1.5_amd64.deb \
  "$HOME/.local/share/treddy/virtualgl-3.1.5"

"$ANDROID_HOME/cmdline-tools/latest/bin/avdmanager" create avd \
  -n treddy_local_test -k 'system-images;android-35;google_apis;x86_64' \
  -d pixel_tablet
```

Do not use `--force` to overwrite another AVD. On sukkot both the dependency and
dedicated AVD have already been set up. SDK discovery defaults to `~/Android/Sdk`;
`ANDROID_SDK_ROOT` or `ANDROID_HOME` can override it. VirtualGL's extracted root
can be set with `TREDDY_VIRTUALGL_ROOT`.

## Normal development loop

From the repository root, leave the emulator owner running in one terminal:

```bash
python3 scripts/android_local.py start
```

Build in any worktree, without acquiring the device lock:

```bash
cd kotlin
./gradlew :app:testDebugUnitTest :app:assembleUiTest :app:assembleUiTestAndroidTest
cd ..
```

Then run the device tests from that same worktree:

```bash
python3 scripts/android_local.py test

# Or a focused class:
python3 scripts/android_local.py test \
  --class com.precor.treadmill.ui.screens.running.NextChangeValueRowTest
```

`test` uses that checkout's unminified `uiTest` and Android-test APKs, installs
them on the exact emulator serial, and checks the instrumentation result rather
than trusting adb's exit status alone. Use `--app-apk` and `--test-apk` for
explicitly selected artifacts. Normal production build settings are unchanged.

For interactive UI inspection:

```bash
python3 scripts/android_local.py view
```

Keep `view` running while taking screenshots or exercising the UI against the
fake board. It owns the emulator job lock until Ctrl-C. Store evidence under `/tmp`
or another directory outside git, and upload relevant images directly to GitHub
issues.

## Profiles and ownership

The fast profile is 1280x800 at 160dpi. For final visual checks, stop the emulator
owner with Ctrl-C and restart at full resolution:

```bash
python3 scripts/android_local.py start --profile full
```

Full is 2560x1600 at 320dpi: the same logical tablet canvas, with more physical
pixels. Full-resolution emulator screenshots supplement, not replace, acceptance
on the actual tablet. Both profiles use four virtual cores and 4GB RAM.

The default console port is 5582 (`emulator-5582`). If overridden, use the same
`--port` for every command. User-global lockfiles live under
`~/.cache/treddy-android`, not in a worktree. Leave the lockfiles on disk: removing
a locked file can create two independent lock domains.

Only one `start` may own the dedicated AVD, and only one `test` or `view` may
control a device at a time across worktrees. Subagents may compile and run JVM
tests concurrently; they must use this runner for emulator jobs. Arbitrary raw
adb commands can bypass cooperative locks, so do not issue them from another
agent while a job owns the device. Do not restart adb or kill other emulators.

## The fake board

The emulator has no treadmill, and must never reach the real one: the Pi BLE
bridge drives the real belt. So the `uiTest` build talks to a fake board instead
(`kotlin/app/src/uiTest/.../fakeboard/FakeBoardGattPort.kt`). It speaks the board's
TRDY-GATT protocol with the app's own encoders, runs programs on its own clock,
reports the belt at the commanded speed, and safety-pauses when keep-alives stop
for 4 s, as the board does. While paused, only Resume moves the belt again.
Its Koin module (`src/uiTest/.../di/GattPortModule.kt`) puts it in place of both
the direct BLE port and the bridge port, whatever transport mode is saved. The
real ports and the bridge's WebSocket client are bound only in `src/realBoard`,
which is compiled into debug and release but not uiTest, so a uiTest build
cannot construct them. The uiTest build also has its own application id,
`com.precor.treadmill.uitest` (test APK `com.precor.treadmill.uitest.test`), so it
installs beside, never over, the real-capable app.

Three checks hold that line:

- `./gradlew :app:verifyFakeBoardRelease` (and `...Debug`) read every compiled
  class header and fail if any class implements `GattPort` other than the three
  real ports (so a renamed or moved copy of the fake fails), or if any class lives
  in the uiTest-only package `com.precor.treadmill.fakeboard`.
  `verifyFakeBoardUiTest` fails unless a `GattPort` implementation exists in that
  package. `assemble<Variant>` and `check` depend on them.
- The runner copies both APKs to a private staging directory, validates the
  copies, and installs exactly those copies. Nothing is installed unless both
  pass. The app must be `com.precor.treadmill.uitest` with no instrumentation and
  must carry the uiTest-only asset `assets/fake_board.txt`. The test APK must be
  `com.precor.treadmill.uitest.test` with instrumentation targeting only the
  uiTest app. Manifests are read with the SDK's `aapt2`, strictly. The root
  `<manifest>` must have exactly one line declaring `package` (any line where
  `package`, an optional resource id and `=` appear, whatever the namespace text),
  and it must be the plain unqualified one, matching `dump badging`. Each
  `<instrumentation>` must have exactly one line declaring `targetPackage`, and it
  must be `android:targetPackage`. Raw values must equal decoded ones. Anything
  else, including an attribute line with no `=`, refuses the APK. Before installing, the
  runner confirms the device is the `treddy_local_test` AVD and uninstalls any
  earlier real-capable `com.precor.treadmill` or `com.precor.treadmill.test`.
- Package names are fixed in the runner, so `--app-apk`/`--test-apk` cannot point
  it at a debug or release build.

The runner writes only two preferences (voice off, microphone already asked),
verifies their readback, and force-stops the app when the job ends. There is no
backend process. Cloud/voice features are not supported by this workflow.
This is a controlled testing workflow, not an OS-level network sandbox.

## Recovery and verification

Ctrl-C the job first, then the emulator owner if needed. The runner terminates
and reaps only its own children. A timed-out test is a failure, not permission to
restart a shared adb server. After a crash, retry `start`; investigate occupied
ports rather than killing an unknown process. Startup checks must confirm
NVIDIA in Android's SurfaceFlinger output, not merely host Vulkan enumeration.
Software fallback is intentionally rejected.

The GPU route uses VirtualGL's EGL backend and the SDK's direct headless QEMU
binary with `ANDROID_EGL_ON_EGL=1` and `ANDROID_EMU_HEADLESS=1`. Ordinary
`emulator -gpu host` under VNC selected llvmpipe on this machine. This workaround
is version-sensitive: reverify after SDK/driver/VirtualGL upgrades.

Run the runner's host-side tests without an emulator:

```bash
python3 -m unittest discover -s scripts/tests -v
```

The initial GPU proof (SDK emulator 36.4.9, NVIDIA 580.173.02) booted in 68.7s;
two Compose layout tests passed in 10.434s initially and 6.03s on a warm rerun.
Those are small-test measurements, not a claim about full-app frame rate or a
controlled software-versus-GPU benchmark. Warm reuse avoids paying boot cost
for each edit/test cycle.

During runner validation on sukkot, the dedicated fast AVD booted in 29.628s
after its initial setup. The focused two-test class passed in 4.664s and 4.687s;
the latter job took **16.70s end to end**, including installs and mock setup.
(This measurement predates the BLE-only app: the UI then reached the lobby through an owned local mock server; it now uses the fake board.) A simultaneous test request timed out on the job lock, as intended.
SIGTERM of the view job reaped its server and force-stopped the app. The Android
build and all 163 JVM tests also passed. These timings vary with host load.

The full profile subsequently booted in 25.811s and passed both layout tests in
7.687s. A job submitted during startup correctly waited for configuration to
finish (35.00s total, including the startup wait). A deliberately nonexistent
test class returned runner exit status 2 despite Android reporting completion
code -1, and its mock backend (since replaced by the fake board) was cleaned up. That is a runner failure-path
check, not a failing reproduction of an application bug.
