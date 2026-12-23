# Archive

This repo holds the current product only. Everything older was removed from `main` on
2026-12-22. Most of it is kept, complete, at the tag **`legacy-2026-12-22`**; the coupler boards
and a few plans that came later are at **`archive-coupler-g-h`**, listed below.

```bash
git show legacy-2026-12-22:python/server.py            # read one file
git worktree add ../treddy-legacy legacy-2026-12-22    # the whole old tree, side by side
```

| What | Where, at `legacy-2026-12-22` |
|---|---|
| Pi serial/GPIO daemon (C++) | `cpp/`, `gpio.json`, `third_party/rapidjson/` |
| Pi Bluetooth daemons (FTMS, heart rate) | `rust/`, `docs/ftms-research.md` |
| Pi web server, AI coach, database, their tests | `python/`, `scripts/dev.sh` and its helpers |
| Pi deploy and OS image builder | `deploy/`, `provisioning/` |
| Pi Zero hat, breadboard wiring, the reverse-engineering story | `hardware/PiZeroHat/`, `HARDWARE.md`, `wiring_diagram.svg` |
| iOS app (talks to the Pi server only) | `ios/` |
| Esp32Tap Wi-Fi/HTTP firmware tier | `hardware/Esp32Tap/firmware/esp32_rs/esp32tap/src/net/`, `coach_core/`, `reqbudget/` |
| C++ firmware application and its profiling tools | `hardware/Esp32Tap/firmware/esp32/main/`, `components/esp_hal/`, `tools/` |
| Wi-Fi/HTTP board tools: updater, acceptance check, app simulator, soak and storm replay | `hardware/Esp32Tap/tools/{ota_deploy,ship_check,appsim,lease_soak,storm_replay}.py` |
| Breadboard build and audit guides, and their tests | `hardware/Esp32Tap/bringup/` |
| Rev A pre-fabrication advice | `hardware/Esp32Tap/PREFAB-ADVICE-FOR-CLAUDE.md` |
| Rev C part selection, JLCPCB stock-lookup client | `hardware/Esp32Tap/bom/REV-C-PART-SELECTION.json`, `hardware/Esp32Tap/tools/jlc_api.py` |
| Finished plans and specs | `docs/superpowers/` (current ones stay on `main`) |

These are not at that tag. They are at `archive-coupler-g-h`:

| What | Where, at `archive-coupler-g-h` |
|---|---|
| Coupler Rev G (first in-line board; superseded by Rev H, then Rev I) | `hardware/CouplerTapG/` |
| Coupler Rev H (6-layer panel, superseded by Rev I) and its quotes | `hardware/TreddyH/` |
| Standalone 3D models of Rev H and Rev I (the Rev I viewer page embeds its own copy) | `hardware/Treddy{H,I}/fab/Treddy-3d.glb` |
| Finished plans: Wi-Fi removal from app and firmware, tablet torture test | `docs/superpowers/plans/2026-12-19-*.md` |

These came out in the second pass, on 2026-12-22. They are at `archive-pre-deadcode`:

| What | Where, at `archive-pre-deadcode` |
|---|---|
| C++ safety core and its tests, doctest, and the Rust-vs-C++ comparison | `hardware/Esp32Tap/firmware/esp32/`, `third_party/`, `hardware/Esp32Tap/firmware/esp32_rs/difftest/` |
| Python copy of the safety logic, and its manifest builder | `hardware/Esp32Tap/firmware/{safety_model,build_safety_manifest}.py` |
| Firmware code nothing called: GPX, stored-run and program-JSON parsing | `hardware/Esp32Tap/firmware/esp32_rs/program_core/src/{gpx,record,json}.rs` |
| Bring-up firmware for a bare ESP32-S3 dev board | `hardware/Esp32Tap/firmware/esp32_rs/{devkit_bringup,bringup_core}/`, `tools/devkit_bench.py` |
| Wi-Fi-era acceptance record, firmware audit, fast-loop plan and benchmark | `hardware/Esp32Tap/docs/ACCEPTANCE_CLOSEOUT.md`, `esp32_rs/2026-07-30-*.md`, `docs/superpowers/plans/2026-07-30-*.md`, `esp32_rs/tools/benchmark_fast.py` |
| Bench experiments the real board made obsolete | `esp32_rs/experiments/{pulse_bench,wdt_qemu_control}/` |
| Unused app code left from the Pi server | `kotlin/` |
| Pi hat files, the Rev C spec and the Rev C release checker | `hardware/Esp32Tap/evidence/{predecessor/,schemas.py}`, `hardware/Esp32Tap/tests/test_evidence.py` |
| Voice speed experiments and their reports | `tools/voice_latency/` |

Rev F, the first coupler-sized board, was never built. Its parts list is now part of Rev I
(`hardware/rev-i/tools/compact_parts.py`). The rest is at `archive-rev-f`:

| What | Where, at `archive-rev-f` |
|---|---|
| Rev F board, panel, enclosure and JLCPCB quotes (`hardware/CouplerTap/` in older tags) | `hardware/rev-f/` |
| The size study that led to it | `hardware/rev-e/study/coupler/` |

The older web UI is at the tag `last-web-ui`.

## Moved, not removed

| Was | Now | Why |
|---|---|---|
| `cpp/captures/` | `firmware/captures/` | Firmware tests replay these recordings |
| `python/tests/voice_audio/` | `tools/voice_audio/` | Voice model evaluation clips |
| `hardware/TreddyH/{bom/JLC-STOCK-SNAPSHOT.json,fab/BOM.csv}` | `hardware/cost-study/treddy_h/` | The cost study is calibrated against Rev H's real quote |

On 2026-12-22 the project's old name for the board, "Esp32Tap", came out of the folder names.
At the tags, and in dated notes, look for the old ones:

| Was | Now |
|---|---|
| `hardware/Esp32Tap/` | `hardware/rev-e/` |
| `hardware/TreddyI/` | `hardware/rev-i/` |
| `hardware/pareto/` | `hardware/cost-study/` |
| `hardware/Esp32Tap/firmware/esp32_rs/` | `firmware/` |
| `hardware/Esp32Tap/firmware/esp32_rs/esp32tap/` | `firmware/treddy/` |
| `hardware/Esp32Tap/tools/{ble_*,migrate_partitions,treddy_ble_proto}.py` | `firmware/tools/` |

Some "Esp32Tap" names stay on purpose. The Rev E board has it printed on it, so its design and
factory files keep it. The board's saved update key, the key file `~/.config/esp32tap/ota_token`,
the `esp32tap-backup` file format and the "esp32tap QEMU-TEST build" marker also keep it, because
boards and files already in use depend on them.

Code comments that cite `python/...`, `cpp/...` or `rust/...` mean the file at the tag.
