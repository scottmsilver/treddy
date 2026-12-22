# C++ test reference (not firmware)

**Status: HOLD, reference only.** Nothing here runs on the board. The firmware is
the Rust one in [`../esp32_rs/`](../esp32_rs/README.md). This C++ copy of the
safety core exists so the tests can run the same inputs through both versions and
check that they agree. No test here substitutes for bench evidence.

The C++ firmware application that used to be here (`main/`, its build files and
most of `components/esp_hal/`) was removed on 2026-12-22. It is at the tag
`legacy-2026-12-22`; its unmerged network tier is at
`archive-esp32tap-cpp-net-tier`.

| Path | Used by |
|---|---|
| `components/portable_core/` | `esp32_rs/difftest`, which compiles it and compares it with the Rust safety core. Origins in `PROVENANCE.md` |
| `components/esp_hal/pins.hpp` | `tools/check_pins.py`, which checks it against `hardware/Esp32Tap/tools/design.py` |
| `host/` | Its own tests, and `esp32_rs/tools/check_case_parity.py`, which requires every case to exist in Rust too |
| `tools/qemu_harness/` | `esp32_rs/tools/verify_harness_copy.py`, which checks the Rust harness against it |
| `tools/qemu_smoke.sh`, `tools/check_pins.py` | Used by the Rust firmware's scripts |

Check all of those before deleting anything here.

```bash
make -C host test    # pin map, no-RTTI guard and the C++ test suites
```

`tools/qemu_harness/run.sh` can no longer build an image from this folder. Run the
harness against the Rust image with `../esp32_rs/tools/run_harness.sh`.

## Safety invariants carried by this code (host-verified only)

- Boot = Proxy, outputs low, relay feedback UNKNOWN until a real GPIO sample.
- Gap-safe emulate entry/exit exactly per PLAN (zero first, tx_enable before
  relay_cmd, 1 ms continuous feedback with a real sample before the 10 ms
  deadline, exact deadlines fail closed). The 10 ms qualification is
  unsatisfiable at the serial task's 5 ms cadence, so relay transfers run
  a dedicated sub-ms sampling window (`portable_core/safety/
  feedback_window.h`, `FEEDBACK_POLL_US`); the host suite drives entry
  AND exit at the real task cadence to prove they complete.
- PLAN entry step 6: the first transmitted burst after emulate entry
  encodes hmph=0/inc=0 even if the owner commanded motion during the
  entry window (`engine/emulate_task_policy.h` defers the
  controller→cycle motion mirror until the first zero burst went out;
  motion acceptance during entry stays model-faithful).
- Clamps: speed 0–120 tenths, incline 0–30 half-pct app limit (0–198
  absolute guard in the cycle engine), 3-hour no-change timeout. The
  timeout zeroes BOTH the cycle engine (wire frames) and the
  authoritative SafetyController motion (`safety_timeout_zero_motion`,
  via `EmulationCycle::consume_safety_timeout()`), so status can never
  report stale motion and the controller→mode mirror cannot resurrect it
  regardless of mirror/tick ordering.
- 4 s manual lease, generation supersession, non-owner ignore; 1.5 s
  console-freshness with complete-valid-frame semantics.

None of this is bench evidence. See `../PLAN.md` "Milestones" and the
treadmill-contact gate checklist before believing anything stronger.
