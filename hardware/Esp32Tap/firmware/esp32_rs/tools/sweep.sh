#!/usr/bin/env bash
# Full gate sweep. FAILS LOUDLY: every gate's status is printed and any failure
# makes the script exit non-zero. Written after a `&& echo` swallowed a failing
# suite and a commit went out with a red test.
set -uo pipefail
cd "$(dirname "$0")/.."
fail=0
run() { local n="$1"; shift
  local t0=$(date +%s)
  if "$@" >/tmp/sweep_$n.log 2>&1; then printf '%-14s PASS  %3ds\n' "$n" "$(( $(date +%s)-t0 ))"
  else printf '%-14s ***FAIL*** %3ds (see /tmp/sweep_%s.log)\n' "$n" "$(( $(date +%s)-t0 ))" "$n"; fail=1; fi; }
# DEEP=1 once added the HTTP adversarial soak and the record-endpoint heap
# storms. Both went with the network tier; the BLE soak (60 rounds of
# accepted and refused writes, 80 maximal program loads) is cheap enough to
# run in test_ble_adversarial.py on every sweep.
S=$(date +%s)
# A gate nothing runs is not a gate. verify_harness_copy.py and
# check_log_contract.sh were both committed, both passing-or-failing on their
# own, and NEITHER was invoked by this script or by build.sh — so the harness
# byte-lock silently diverged (the parallel-safety fix landed in one of the two
# copies) and nothing noticed. They run here now, first, because they are fast
# and because a diverged harness invalidates every gate below them.
run harnesslock python3 tools/verify_harness_copy.py
run build      bash tools/build.sh
run logcontr   bash tools/check_log_contract.sh
run safety     cargo test --manifest-path safety_core/Cargo.toml -q
run reqbudget  cargo test --manifest-path reqbudget/Cargo.toml -q
run progcore   cargo test --manifest-path program_core/Cargo.toml -q
# The coach tier's judgement, host-only and ~0 s. EVERY property that decides
# what a model reply MEANS lives here: the bounded streaming extractor, the
# clamps applied to a tool call, and the truncation salvage. The live endpoint
# is DELIBERATELY not a gate (it needs a real key, it is nondeterministic, and
# it costs money), so this file is what stands in for it — which is why its
# fixtures are the failure shapes rather than the happy path.
run coachcore  cargo test --manifest-path coach_core/Cargo.toml -q
# The BLE protocol tier. Pure, host-only, ~1 s — and it is where nearly all the
# real BLE behaviour lives, because the radio itself CANNOT be tested here
# (QEMU has no BLE). Every vector is the Pi daemon's, ported byte for byte, so
# a regression means a phone that worked against the Pi would see different
# bytes from the ESP32.
run blecore    cargo test --manifest-path ble_core/Cargo.toml -q
# The log ring behind LogJson: bounded retention that evicts the oldest WHOLE
# lines, the tail line limit, JSON escaping. A pure module inside the
# firmware crate, so it is compiled alone by rustc (~1 s).
run logring    bash tools/logring_host_test.sh
run difftest   cargo test --manifest-path difftest/Cargo.toml -q
# THE QEMU TIER. The test image is BLE-only (qemu-test,ble): every scenario
# drives the board through the radio-free half of the Treddy GATT and FTMS
# paths (`QT ble_gatt_w`/`ble_gatt_r`/`ble_cp`) or the shim, and observes it
# through STATE_NOTIFY, QTSTATE, the audit ring and the wire. QEMU has no BLE
# radio, so every scenario also runs against a device whose radio failed to
# come up, which is what test_ble_degraded_safety.py states explicitly.
run normalexit env -C tools/qemu_scenarios python3 -m pytest test_normal_exit.py -q
# The QEMU fixture's own teardown contract: a host QEMU that dies under a
# passing body fails the test.
run teardown   env -C tools/qemu_scenarios python3 -m pytest test_conftest_teardown.py -q
# Programs over Treddy: start at zero, rollback, pause/resume/skip/prev, stop,
# completion and its LastRunJson latch, the pinned clock races (7cw9).
run bleprogram env -C tools/qemu_scenarios python3 -m pytest test_ble_program.py -q -n 4
# The program owns app motion: a Treddy speed starts or splits a manual
# program, speed 0 ends it as a user stop.
run blemotion  env -C tools/qemu_scenarios python3 -m pytest test_ble_program_motion.py -q -n 3
run bledeadman env -C tools/qemu_scenarios python3 -m pytest test_ble_deadman.py -q -n 3
# Mandatory adversarial gate: all attacks A-G, including relay fault
# injection and recovery and sticky physical-console takeover.
run bleattacks env -C tools/qemu_scenarios python3 -m pytest test_ble_attacks.py -q -n 3
run blestop    env -C tools/qemu_scenarios python3 -m pytest test_ble_stop_and_lease.py -q -n 3
run blehandbk  env -C tools/qemu_scenarios python3 -m pytest test_ble_handback.py -q -n 2
run blesession env -C tools/qemu_scenarios python3 -m pytest test_ble_session.py -q -n 3
run blebus     env -C tools/qemu_scenarios python3 -m pytest test_ble_bus.py -q -n 2
run bleident   env -C tools/qemu_scenarios python3 -m pytest test_ble_identity.py -q -n 3
run blesuper   env -C tools/qemu_scenarios python3 -m pytest test_ble_supervisor.py -q -n 2
run bleadvers  env -C tools/qemu_scenarios python3 -m pytest test_ble_adversarial.py -q -n 3
run blehrm     env -C tools/qemu_scenarios python3 -m pytest test_ble_hrm.py -q -n 2
run bletreddy  env -C tools/qemu_scenarios python3 -m pytest test_ble_treddy.py -q -n 2
# Advertising with no IP endpoint: name and Treddy service, no endpoint
# field, no retry loop.
run blebeacon  env -C tools/qemu_scenarios python3 -m pytest test_ble_beacon.py -q
# The device with NO WORKING RADIO. The first BLE-enabled image REBOOT-LOOPED,
# because `nimble_port_init` does not return an error when the controller
# cannot come up: it assert()s inside the closed-source blob, which panics,
# which resets the SoC, which drops the relay mid-run. The guard in front of
# that call is what this gate holds in place.
run bledegrade env -C tools/qemu_scenarios python3 -m pytest test_ble_degraded_safety.py -q -n 3
# The BLE tier's BELT EDGE, with no radio. `access_cb`'s mbuf copy is the only
# part of a Control Point write that needs Bluetooth; everything below it is
# ordinary Rust on the real controller, and `QT ble_cp` drives exactly that.
run blecp      env -C tools/qemu_scenarios python3 -m pytest test_ble_control_point.py -q -n 4
# BLE OTA through the real `ota_ble` handlers and the real IDF update path:
# the token, the belt interlocks, apply + confirm, bootloader rollback and the
# stale tail (ble_ota_deploy.py drives the apply and rollback cases).
run bleota     env -C tools/qemu_scenarios python3 -m pytest test_ble_ota.py -q -n 4
run smoke      bash tools/qemu_smoke.sh
run scenarios  env -C tools/qemu_harness python3 -m pytest test_scenarios.py -q -n 4
if [ -n "${DEEP:-}" ]; then
  :
fi
echo "SWEEP: $(( $(date +%s)-S ))s  $([ $fail -eq 0 ] && echo ALL GREEN || echo HAS FAILURES)"
exit $fail
