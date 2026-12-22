# Treddy (CouplerTap Rev G) Ground Connection Log

Target: `hardware/CouplerTapG/kicad/Treddy.kicad_pcb` at 61.0 x 16.2 mm with **0 DRC violations and 0 unconnected items** at every severity.

## Baseline (2026-11-30)
- Pinned route at 61.0 x 16.2 mm (`GND_TIE_PADS` = 11 pads via generic `fan_out()`).
- DRC: **0 violations, 1 unconnected** (`Zone 'GND_In1.Cu'` <-> `Zone 'GND_F.Cu'`, isolated island containing `R24.2` at `(39.69, 0.95)`).
- Inspection showed generic `fan_out()` created long cross-part GND keepout walls (`C13-C14`, `C21-C23`, and with `R4.2`: `R29-R4-R5-U3`), and put `R24.2`'s via west at `(39.04, 0.95)` blocking the `PIN4_PASS` corridor.

## Attempt 1 — Hand-placed `add_ground_ties()` + reroute at 61.0 mm
- Added `Generator.add_ground_ties()` in `tools/gen_pcb.py` (called right after `add_usb_ground()`, before `fan_out()`), deterministically hand-placing 10 compact `GND_TIE_VIA` (0.45/0.30 mm) vias for 14 pads relative to their pads:
  - `R24.2`: south `(cx, cy + 0.775)` -> `(39.690, 1.725)` (between R24.2 and R9.2, keeping the north/west `PIN4_PASS` corridor clear)
  - `C13.2 + C14.2`: shared via west `(cx - 0.70, mid_y)` -> `(22.820, 6.250)`
  - `R29.2`: north `(cx, cy - 0.72)` -> `(30.210, 3.680)` (outside `+8V_RAW` band)
  - `R4.2 + R5.2`: shared via north `(mid_x, y - 0.65)` -> `(31.600, 5.140)`
  - `U3.2`: west under body `(cx - 0.70, cy)` -> `(28.925, 6.250)`
  - `C21.2 + C23.2`: shared via between pads `(mid_x, mid_y)` -> `(27.150, 11.975)`
  - `D5.2`, `D7.2`: west under each diode body `(cx - 0.70, cy)` -> `(17.450, 6.570)`, `(17.450, 9.630)`
  - `U7.3 + R28.2`: shared via SE of U7.3 `(cx + 0.90, cy + 0.45)` -> `(23.362, 13.600)`
  - `U4.2`: west under body `(cx - 1.05, cy)` -> `(47.488, 2.300)`
- Rerouted at 61.0 mm (`TREDDY_GROUND_ROUNDS=0`, 1 repair round for `+5V_RLY`, 0 unrouted from Freerouting, 0 stuck vias).
- DRC: **1 violation, 1 unconnected**:
  - Violation: `0.1459 mm` vs `0.1500 mm` clearance between a walked `K1_NC_FB` track segment at `(38.0, 6.0)` and `RELAY_RTN` (Power class, 0.15 mm) on `B.Cu`. Root cause: `_blocked_grid()` hardcoded `JUMPER_CLEARANCE` (0.11 mm) instead of per-netclass `self._need(None, net, other_net)`.
  - Unconnected: `C10.2` (GND on `B.Cu`) sat in a 5.20 mm² isolated `GND_B.Cu` pour island reaching `(23.73, 6.27)` — 0.91 mm from the `C13`/`C14` GND via at `(22.82, 6.25)` through open board space. Root cause: `ground_jumpers()` seeded its BFS only from `pad["center"]` instead of also seeding from free cells inside the pad's isolated pour island.

## Attempt 2 — Fix `_blocked_grid()` netclass clearances + pour-island seeding in `ground_jumpers()` (re-settle Attempt 1 route, no re-roll)
- Fixed `_blocked_grid()` and `ground_jumpers()` in `tools/gen_pcb.py` to enforce per-netclass clearance (`max(JUMPER_CLEARANCE, self._need(None, net, other_net))`) and via hole clearance (`HOLE_CLEARANCE`) against pads, vias, and tracks.
- Updated `ground_jumpers()` to load the filled board and also seed its BFS from unblocked cells inside any isolated GND pour outline touching an unconnected pad, so a short jumper track (or via) can tie the island directly into the nearest GND via/pad.
- Re-settled Attempt 1's `repair1` router result (`0` stuck vias, `2` floor vias <= `MAX_FLOOR_VIAS=5`), pinned `kicad/Treddy.routes.json`, and rebuilt `kicad/Treddy.kicad_pcb` via `/usr/bin/python3 hardware/CouplerTapG/tools/gen_pcb.py` (using the pinned route, exit 0).
- DRC: **0 violations, 0 unconnected** at 61.0 x 16.2 mm.
- `pass_through.py`: **PASS** (`+8V_RAW` band narrowest 3.083 mm -> +5.0 C at 2 A in 1 oz inner copper).
