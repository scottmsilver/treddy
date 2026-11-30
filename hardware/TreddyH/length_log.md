# Treddy Rev H Length Search Log

Board width (Y): 16.2 mm  
Board thickness: 1.2 mm (JLCPCB `JLC061211-7628` `1.202 mm` 6-layer controlled-impedance stackup, ENIG, free POFV, 1 oz outer / 1 oz [`30 um` min finished] inner copper)  
Flush RJ45 jacks (`JACK_X = 8.02 mm`, mouth overhangs 1.40 mm past each short edge)

## Attempts

| Length (mm) | Config / Fix State | Work Dir | Result | Notes |
|---|---|---|---|---|
| 48.0 | Post-fix placement check (`0.40/0.20` POFV, `clearance=0.20` fanout) | `kicad/.route-48.0` (removed) | PLACE FAIL | Courtyard overlap `J3/TP7`, `R27/FID2`; middle-zone squeeze hits anchored J3/J2 parts |
| 49.0 | Post-fix placement check (`0.40/0.20` POFV, `clearance=0.20` fanout) | `kicad/.route-49.0` (removed) | SILK TIGHT | `MOTOR` silkscreen blocked near `(34.8, 8.9)` due to `PWR` shifting down into Y=7.9 |
| 50.0 | Post-fix placement check (`0.40/0.20` POFV, `clearance=0.20` fanout) | `kicad/.route-50.0` (removed) | SILK TIGHT | `Treddy` silkscreen clipped near `(18.45, 3.2)` as `K1` moved west |
| 51.0 (pre-fix) | `0.35/0.20` vias, `fan_out` `0.15` clearance, 8-gon keepout | `kicad/.route-51.0` | FAIL (pass 0: 37 DRC violations, 7 unconnected; killed during repair1) | `hole_clearance` < 0.20 mm on `0.35/0.20` vias; `U2-4`/`U3-2`/`R23` keepouts blocked `VIN`/`USB_DP`/`USB_DN`/`RELAY_CMD` |
| 52.0 (pre-fix) | `0.35/0.20` vias, `fan_out` `0.15` clearance, 8-gon keepout | `kicad/.route-52.0` | FAIL (pass 0: 62 DRC violations, 9 unconnected; killed during repair1) | Same root causes as 51.0 pre-fix |
| 53.0 (pre-fix) | `0.35/0.20` vias, `fan_out` `0.15` clearance, 8-gon keepout | `kicad/.route-53.0` | FAIL (pass 0: 38 DRC violations, 8 unconnected; killed during repair1) | Same root causes as 51.0 pre-fix |
| 50.5 | `0.40/0.20` vias, `clearance=0.20` fanout, 16-gon keepout | `kicad/.route-50.5` | FAIL (DRC: 0 violations, 1 unconnected) | Rebuilt from pinned route (589 tracks, 72 routed vias); isolated `GND_B.Cu` pour island and `MOTOR` silkscreen displaced to X=18.50 |
| 51.0 | `0.40/0.20` vias, `clearance=0.20` fanout, 16-gon keepout | `kicad/.route-51.0` | FAIL (DRC: 0 violations, 2 unconnected) | Rebuilt from pinned route (563 tracks, 71 routed vias); `C11.2` (`GND`) + isolated `GND_B.Cu` pour island, and `MOTOR` silkscreen displaced to X=18.60 |
| **52.0** | `0.40/0.20` vias, `clearance=0.20` fanout, 16-gon keepout | `kicad/.route-52.0` (promoted & removed) | **PASS (DRC: 0 violations, 0 unconnected; all gates pass)** | 558 routed tracks, 68 routed vias, 64 plane vias, 37 late GND tie vias (0 jumpers needed); `MOTOR` beside J2, all labels clean, `pass_through.py` PASS (`+4.1 C` at 35 um / `+5.3 C` at 30 um), panel 5 tabs, enclosure 74/74 PASS; live JLC single (`$325.37`) & 2x3 panel (`$411.50`) quotes + 2D preview OK (`fab/quote/QUOTE.md`) |
| 53.0 | `0.40/0.20` vias, `clearance=0.20` fanout, 16-gon keepout | `kicad/.route-53.0` | FAIL (DRC: 0 violations, 1 unconnected) | 562 routed tracks, 70 routed vias; `GND_B.Cu` <-> `GND_In4.Cu` isolated pour island |
