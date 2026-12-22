# Archive

This repo holds the current product only. Everything older was removed from `main` on
2026-12-22 and is kept, complete, at the tag **`legacy-2026-12-22`**.

```bash
git show legacy-2026-12-22:python/server.py            # read one file
git worktree add ../treddy-legacy legacy-2026-12-22    # the whole old tree, side by side
```

| What | Where, at the tag |
|---|---|
| Pi serial/GPIO daemon (C++) | `cpp/`, `gpio.json`, `third_party/rapidjson/` |
| Pi Bluetooth daemons (FTMS, heart rate) | `rust/`, `docs/ftms-research.md` |
| Pi web server, AI coach, database, their tests | `python/`, `scripts/dev.sh` and its helpers |
| Pi deploy and OS image builder | `deploy/`, `provisioning/` |
| Pi Zero hat, breadboard wiring, the reverse-engineering story | `hardware/PiZeroHat/`, `HARDWARE.md`, `wiring_diagram.svg` |
| iOS app (talks to the Pi server only) | `ios/` |
| Esp32Tap Wi-Fi/HTTP firmware tier | `hardware/Esp32Tap/firmware/esp32_rs/esp32tap/src/net/`, `coach_core/`, `reqbudget/` |
| C++ firmware application and its profiling tools (the C++ test reference stays) | `hardware/Esp32Tap/firmware/esp32/main/`, `components/esp_hal/`, `tools/` |
| Finished plans and specs | `docs/superpowers/` (current ones stay on `main`; so does the fast-inner-loop plan, because a firmware test runs a script in it) |

The older web UI is at the tag `last-web-ui`.

## Moved, not removed

| Was | Now | Why |
|---|---|---|
| `cpp/captures/` | `hardware/Esp32Tap/firmware/captures/` | Firmware tests replay these recordings |
| `python/tests/voice_audio/` | `tools/voice_audio/` | Voice model evaluation clips |
| `hardware/PiZeroHat/README.md`, `kicad/WIRING.md`, `kicad/PiZeroHat.kicad_{sch,pcb}`, and the 2026-07-24 Rev C spec | `hardware/Esp32Tap/evidence/predecessor/` | The fabrication gate checks them by hash |

Code comments that cite `python/...`, `cpp/...` or `rust/...` mean the file at the tag.
