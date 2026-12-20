# Tablet torture test — design

## Why

The board-side torture suite (`hardware/Esp32Tap/tools/ble_safety_torture.py`) runs from a
computer and proves the board. Nothing proves the tablet's half of the link: the Samsung BLE
stack (GATT 133), the bridge WebSocket over the tablet's Wi-Fi, BLE Auto's choosing, fallback
and switching (`SmartGattPort`, rewritten in 8630769), and whether the app's keep-alives keep
flowing while the app is busy. Thursday 2026-12-17 a walk paused at 06:05 because the tablet's
keep-alive lapsed past the board's 4 s lease while on the bridge, cause unknown
(precor-9_3x-xdhx). The owner wants one test that goes after all of it: find what caused that
pause, give confidence in the new Auto, and catch link bugs before a workout does.

## Goals

- Run on the tablet, inside the real app process, over the real link code
  (`BleTreadmillEngine` → `SmartGattPort` → `AndroidBleGattPort` / `BridgeGattPort`), with the
  real UI, voice and wake word alive — so "the app was busy" can show up.
- Start from the tablet (Debug Console → Torture test) or from a computer over adb.
- Every step ends pass/fail with numbers; a live checklist on screen; a JSON report saved on
  the tablet for pulling over adb.
- Read the board's side over BLE (`fetchBulkJson(LOG_JSON)`): keep-alive lease expiries,
  stops, reconnects — and compare with what the tablet saw.
- A long soak on an empty moving belt (default 45 min) with keep-alive timing on every beat and
  injected faults along the way.

## Non-goals

- Proving the board itself (the Python suite does that; FTMS, ATT fuzzing stay there).
- Turning the tablet's Wi-Fi or Bluetooth radio off from the app (Android forbids it). Real
  radio loss is a guided step or done by the operator over adb (below).
- Release builds. It is reachable only in a debuggable build.
- Load-testing with a person on the belt. The soak runs on an empty belt.

## Anti-goals (a failure even if it "works")

- The belt moves without the owner's on-screen "belt is clear" tap on the tablet in that run.
  Not even an adb start may move the belt without that tap.
- The test leaves the belt moving, a program loaded and running, or the app on a link mode the
  owner did not have. It restores the transport mode and always ends with a stop confirmed by
  the board's own report of 0 speed.
- A step "passes" by retrying or loosening a bound. A flaky step is a failed step, reported.
- The test edits workout history, profiles or saved workouts.

## Constraints

- Board: MAX_PERIPHERALS = 2. The bridge holds one slot when the Pi is up; the tablet direct
  link is the other.
- Board lease: 4 s since the last keep-alive → belt held at zero; peer disconnect → belt held
  at zero immediately. Board 3-hour session timeout.
- Belt cap: 2.0 mph hard, 1.5 mph default (same as the Python suite); incline 0.
- The soak is unattended-capable but the owner must be nearby: the on-screen Stop stays
  visible the whole time, and the console's own stop still works.
- No hard-coded server URL or model ID; bridge host comes from preferences as today.
- No new dependencies.

## Approaches

1. **Built into the debug app (chosen).** Runs in the real process with the real UI and load;
   startable by tap or adb; costs a debug-only screen and test code in the app.
2. Android instrumentation test. Clean pass/fail from adb, but a bare process (no "busy app"),
   needs the app stopped (two-slot board), and needs a computer every run.
3. A Pi-side driver remote-controlling the app. Most realistic faults (it can really stop the
   bridge), but two halves to keep in sync, and not "from the tablet".

The owner picked 1.

## The design

### Where it lives

- `torture/` package in `kotlin/app/src/main` (alongside `ble/`): a `TortureRunner` that runs
  steps in order, each step a small class with `name`, `needsBelt`, and
  `suspend fun run(ctx): StepResult`. `ctx` gives the engine, the `SmartGattPort`, preferences,
  the flight recorder, a clock, and a `belt` guard.
- Reachable only when `ApplicationInfo.FLAG_DEBUGGABLE` is set — the same gate the existing
  adb helpers in `MainActivity` use (`ACTION_SET_GEMINI_KEY`, `ACTION_VOICE_AUDIO_FILTER`).
- A "Torture test" row in Debug Console opens a `TortureScreen`: suite picker (Quick / Belt /
  Soak), the "belt is clear" confirmation, a live checklist (step, state, key number), a big
  Stop, and the report path at the end.
- adb: `am start -n com.precor.treadmill/.MainActivity -a com.precor.treadmill.TORTURE
  --es suite quick|belt|soak [--ei soak_min N] [--ef mph X]`. It opens the screen and starts
  the suite; belt suites then wait for the on-screen tap.

### Belt guard (one place, used by every belt step)

- Refuses to start unless: the owner tapped "belt is clear" in this run, the board's fresh
  state shows not RUNNING and speeds ≤ 0, and the mph asked is ≤ the cap.
- Every belt step runs inside `belt.use { }`, whose `finally` sends Stop, then (if no state
  frame shows 0 within 2 s) EmergencyStop, then waits for a board state frame showing not
  RUNNING and speed 0; failing that it reports FAIL loudly and keeps sending Stop.
- Leaving the screen, the app going to background, or the Stop button ends the suite through
  the same path.

### Steps

Quick (belt still; ~5 min; safe any time):
- **Q1 Baseline:** current mode, link, RSSI (Auto probe), board firmware/log baseline (board
  log line count, lease-expiry count).
- **Q2 Stop round-trip:** 50 Stop commands on the current link, latency p50/p95/max; then the
  same on the other link (force Direct, force Bridge). Pass: p95 under a bound set from the
  first run's numbers (recorded, then fixed in code), zero failures.
- **Q3 Connect churn:** 10 disconnect/connect cycles per link, each to "connected + fresh state
  frame". Pass: all reconnect within a bound; afterwards exactly one link active, no leaked
  direct connection (board's peer count from its log stays ≤ 2).
- **Q4 Mode flip:** 20 random flips among Auto / Direct / Bridge with 0–3 s between; ends on
  each mode once. Pass: always settles on one working link within a bound; flight log shows
  no switch while unsafe.
- **Q5 Keep-alives under load:** 2 min each of (a) idle, (b) CPU load on all cores at
  background priority plus heavy Compose animation, (c) a command flood (non-motion reads and
  BULK fetches). Pass: no keep-alive gap ≥ 2 s (`KeepAliveWatch` hb_gap), board log shows no
  lease expiry.

Belt (needs the tap; ~10 min):
- **B1 Stop while moving:** start a quick program at the soak speed, wait for the belt to reach
  it, Stop; time command → board state 0. Repeat with Pause, Resume, Pause→EmergencyStop.
- **B2 Link loss while moving:** while moving, drop the active link from the app
  (direct: force-close the GATT; bridge: close the WebSocket). Pass: board reports the belt at 0
  within 4 s + margin (lease) or at once (peer disconnect), app reconnects, Auto did not switch
  links during the run.
- **B3 Auto holds while moving:** on the bridge with the belt moving and direct in range, run
  Auto's recheck path (short recheck timing for the test). Pass: no switch.

Soak (needs the tap; default 45 min, empty belt, 1.5 mph):
- Belt runs at the soak speed with the app's normal running screen up (real load). Every
  keep-alive is timed and recorded (send time, ack time, link). The board log is pulled every
  5 min and at the end.
- Faults every 5 min, in turn: command flood for 30 s; CPU load for 60 s; a link drop (as B2),
  after which the runner restarts the belt (the run's single "belt is clear" tap covers these
  restarts); a forced mode change while moving (owner's decision: allowed — the belt must stop
  at once on the old link's disconnect and the app must come up cleanly on the new link).
- Optional guided radio step: the screen asks the owner (or adb: `svc wifi disable`) to cut
  Wi-Fi for 20 s, then restore. Pass: belt stopped by the board if on the bridge, clean
  recovery after.
- Pass: no keep-alive gap ≥ 2 s outside injected faults; every board lease expiry lines up with
  an injected fault; belt stopped at every fault that must stop it.

Guided Auto walk-away (separate, optional, belt still): the screen says "carry me out of
range"; it watches Auto pick the bridge (with RSSI), then "bring me back"; it watches the move
to direct within the recheck interval. Pass/fail per transition.

### Report

`files/torture/<timestamp>.json` on the tablet: build, commit, suite, each step's result and
numbers, keep-alive histogram and every gap, board log excerpts around failures, and the
flight-recorder line range covering the run. A one-screen summary at the end. Pull with
`adb shell run-as com.precor.treadmill cat files/torture/<file>`.

### Tests

- Unit: the runner (ordering, a failing step does not stop later belt-still steps, a belt step
  failure always runs the belt guard's stop), the belt guard (refuses without tap, refuses when
  moving, cap enforced, stop path on exception and on cancel), report assembly.
- Fakes for the engine/port as in `SmartGattPortTest`.
- On the device: Quick suite run on the tablet at the treadmill, then Belt, then a short soak
  (10 min) before the first full soak.

## Decisions settled after the builder check

- **Fault hooks in the link code (builder's call, made here):** a debuggable-only
  `dropLinkForTest()` on `GattPort` (direct: close the GATT without the normal teardown;
  bridge: close the WebSocket abruptly; `SmartGattPort` forwards to the active port). Real
  failure paths, no decorator. Mode changes already reconnect: `TreadmillViewModel` collects
  `prefs.transportMode` and rebuilds the link, so steps force a mode by writing the preference.
- **Keep-alive timing:** the engine exposes a `keepAlives: SharedFlow<KeepAliveSample>`
  (sent at, done at, link, error) next to the existing `KeepAliveWatch`; the test collects it.
  The engine sends one every 1 s (`DEFAULT_HEARTBEAT_MS`), so the 2 s gap bound means one
  missed beat and the 4 s lease means three.
- **Mode change while moving (owner's decision, 2026-12-19):** kept as today. A forced
  Direct/Bridge/Auto change mid-workout reconnects; the board stops the belt on the disconnect.
  Tests assert that stop and a clean reconnect, not a refusal. Only Auto's own switching is
  refused while moving.
- **B3 is a real assertion, not trivial:** Auto's recheck does run while on the bridge; the
  guard is `safeToSwitch()` refusing on fresh moving frames. B3 proves it holds with real
  frames and real timing.
- **A link that is not there:** a step that needs the bridge or direct link when it is
  unavailable is SKIPPED with the reason; the suite's verdict is then "incomplete", never
  "pass".
- **Wi-Fi mode:** the suite refuses to start in `wifi_legacy` and asks for a BLE mode. The
  owner's mode is saved in a preference marker at start and restored at the end; if the app
  dies mid-run, the next launch restores it and clears the marker.
- **Screen and background:** the screen is kept on for the whole run. During belt steps and the
  soak the app shows the real running screen with a slim torture strip (current step, gap
  count, Stop); the full checklist is on `TortureScreen` before and after. Going to the
  background ends the run through the belt guard.
- **Board log:** match the firmware's own strings (`control: app deadman expired`, peer
  connect/disconnect, `session_runtime: ended`) and record the board firmware version in the
  report; the builder reads the firmware source for the exact strings.

## Left to the builder

- Exact latency and reconnect bounds (set from the first real run, then fixed).
- How CPU load and Compose animation load are generated.
- The Guided walk-away screen wording.
- Whether the command flood includes BULK fetches of `LOG_JSON` or a lighter read.
