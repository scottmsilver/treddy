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
| C++ firmware application and its profiling tools (the C++ test reference stays) | `hardware/Esp32Tap/firmware/esp32/main/`, `components/esp_hal/`, `tools/` |
| Wi-Fi/HTTP board tools: updater, acceptance check, app simulator, soak and storm replay | `hardware/Esp32Tap/tools/{ota_deploy,ship_check,appsim,lease_soak,storm_replay}.py` |
| Breadboard build and audit guides, and their tests | `hardware/Esp32Tap/bringup/` |
| Rev A pre-fabrication advice | `hardware/Esp32Tap/PREFAB-ADVICE-FOR-CLAUDE.md` |
| Rev C part selection, JLCPCB stock-lookup client | `hardware/Esp32Tap/bom/REV-C-PART-SELECTION.json`, `hardware/Esp32Tap/tools/jlc_api.py` |
| Finished plans and specs | `docs/superpowers/` (current ones stay on `main`; so does the fast-inner-loop plan, because a firmware test runs a script in it) |

These are not at that tag. They are at `archive-coupler-g-h`:

| What | Where, at `archive-coupler-g-h` |
|---|---|
| Coupler Rev G (first in-line board; superseded by Rev H, then Rev I) | `hardware/CouplerTapG/` |
| Coupler Rev H (6-layer panel, superseded by Rev I) and its quotes | `hardware/TreddyH/` |
| Standalone 3D models of Rev H and Rev I (the Rev I viewer page embeds its own copy) | `hardware/Treddy{H,I}/fab/Treddy-3d.glb` |
| Finished plans: Wi-Fi removal from app and firmware, tablet torture test | `docs/superpowers/plans/2026-12-19-*.md` |

The older web UI is at the tag `last-web-ui`.

## Moved, not removed

| Was | Now | Why |
|---|---|---|
| `cpp/captures/` | `hardware/Esp32Tap/firmware/captures/` | Firmware tests replay these recordings |
| `python/tests/voice_audio/` | `tools/voice_audio/` | Voice model evaluation clips |
| `hardware/PiZeroHat/README.md`, `kicad/WIRING.md`, `kicad/PiZeroHat.kicad_{sch,pcb}`, and the 2026-07-24 Rev C spec | `hardware/Esp32Tap/evidence/predecessor/` | The fabrication gate checks them by hash |
| `hardware/TreddyH/{bom/JLC-STOCK-SNAPSHOT.json,fab/BOM.csv}` | `hardware/pareto/treddy_h/` | The cost study is calibrated against Rev H's real quote |

Code comments that cite `python/...`, `cpp/...` or `rust/...` mean the file at the tag.
