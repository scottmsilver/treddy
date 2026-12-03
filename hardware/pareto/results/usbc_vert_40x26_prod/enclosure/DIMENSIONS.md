# Treddy (`usbc_vert_40x26_prod`) Enclosure Dimensions

Parametric support-free FDM snap-fit enclosure for `hardware/pareto/results/usbc_vert_40x26_prod/board.kicad_pcb` (`52.0 × 26.0 × 1.60 mm` 4-layer single-sided `F.Cu` assembly with onboard ceramic chip antenna `J4`, flush `MJ56881` RJ45s, and vertical top-entry `GT-USB-7051A` USB-C).

All numbers are locked to `../board.kicad_pcb` by [`sync_scad.py`](sync_scad.py) and CSG-verified by [`validate_enclosure.py`](validate_enclosure.py).

## Overall Envelope

| Metric | `usbc_vert_40x26_prod` | `Treddy H` (ref) | `Treddy I` (ref) |
| :--- | :---: | :---: | :---: |
| **PCB size** | `52.0 × 26.0 × 1.60 mm` | `52.0 × 16.2 × 1.20 mm` | `90.0 × 18.8 × 1.20 mm` |
| **Outer enclosure (`L × W × H`)** | **`54.80 × 28.80 × 17.10 mm`** | `54.8 × 19.3 × 20.9 mm` | `92.8 × 21.7 × 17.1 mm` |
| **Bounding volume** | **`26.99 cm³`** | `22.10 cm³` | `34.44 cm³` |
| **Walls (`X / Y0 / Y1`)** | `1.20 / 1.20 / 1.20 mm` (symmetric) | `1.2 / 1.5 / 1.2 mm` | `1.2 / 1.5 / 1.2 mm` |
| **Floor / Ceiling** | `1.20 mm / 1.20 mm` | `1.20 mm / 1.20 mm` | `1.20 mm / 1.20 mm` |
| **Chamfers & Waist Reveal** | `0.80 mm` 45° outer, `0.30 mm` V-groove | `0.8 mm` / `0.3 mm` | `0.8 mm` / `0.3 mm` |
| **Snap-fit joints** | `4.00 mm` lap joint, `2×2` Y-wall snaps | `4.0 mm` lap, `2×2` Y snaps | `4.0 mm` lap, `3×2` Y snaps |

## Vertical Top-Entry USB-C Sculpted Funnel & Dust Seal (`J3` `GT-USB-7051A`)

* **J3 center:** `(20.95, 22.45)` on `F.Cu` (`8.94 × 3.20 mm`, `R1.60` steel barrel rising `10.50 mm` above `F.Cu` to `z = 13.70 mm`).
* **Top plug well:** `12.80 × 7.00 mm` (`R3.20` stadium) with `0.50 mm` 45° top lead-in bevel down to `z = 13.55 mm` (`0.15 mm` below `J3`'s rim so standard `12.4 × 6.6 mm` molded plugs seat flush onto `J3` steel rather than bottoming on plastic).
* **45° dust-sealing funnel & cuff:** At `z = 13.55 -> 11.80 mm`, a ~44.7° support-free inward funnel narrows from `12.80 × 7.00 mm` down to a **`9.34 × 3.60 mm` (`R1.80`) sealing cuff** (`1.10 mm` wall) that hugs `J3`'s stainless barrel with a tight `0.20 mm` radial gap down `3.20 mm` to `z = 10.50 mm` (ending with a `0.30 mm` 45° bottom snap lead-in chamfer). Completely seals off the PCB cavity from dust while clearing all SMDs (`>= 5.8 mm` above nearby components) and `J1` (`0.24 mm` clear).

## Optical & Connector Features

* **Flush RJ45 mouths (`CONSOLE` / `MOTOR`):** `15.60 × 12.75 mm` openings in both `1.20 mm` X end walls (`0.20 mm` radial gap + `1.20 mm` wall = `1.40 mm`, dead flush with `MJ56881` `-1.40 mm` overhang).
* **LED light pipes (`LED1` / `LED2`):** Two discrete `2.40 mm` OD / `1.40 mm` ID chimney tubes descending to `z = 6.00 mm` (`0.50 mm` above `K2` SSR height). Supports clear filament light-pipe inserts or open view ports.
* **Engraved labels:** `0.40 mm` deep `Quicksand Bold` (`"Treddy"`, `"CONSOLE"`, `"MOTOR"`, `"USB-C"`), keeping `0.80 mm` solid plastic behind every glyph.

## Recommended 3D Printing Settings

* **Material:** PETG or ABS (matte charcoal / slate PETG recommended). Plastic only — internal 2.4 GHz ceramic chip antenna `J4` requires non-conductive housing.
* **Orientation:** Print [`treddy_base.stl`](treddy_base.stl) floor-down and [`treddy_lid.stl`](treddy_lid.stl) ceiling-down (already pre-oriented via `part="lid_print"`).
* **Supports:** **None (`0` supports)**. All overhangs (snap ramps, lap feet, bevels) are 45° or bridged short spans.
* **Nozzle / Layer height:** `0.4 mm` nozzle, `0.15 mm` or `0.20 mm` layer height, `3` perimeters / `100%` infill for `1.2 mm` walls.
