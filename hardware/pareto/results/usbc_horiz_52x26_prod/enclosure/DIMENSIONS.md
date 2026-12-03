# Treddy (`usbc_horiz_52x26_prod`) Enclosure Dimensions

Parametric support-free FDM snap-fit enclosure for `hardware/pareto/results/usbc_horiz_52x26_prod/board.kicad_pcb` (`60.0 × 26.0 × 1.60 mm` 4-layer single-sided `F.Cu` assembly with onboard ceramic chip antenna `J4`, flush `MJ56881` RJ45s, aligned `LED1`/`LED2` light pipes, and flush side-entry `TYPE-C-31-M-12` USB-C with `R4`/`R5` `5.1 kΩ` CC pull-downs).

All numbers are locked to `../board.kicad_pcb` by [`sync_scad.py`](sync_scad.py) and CSG-verified by [`validate_enclosure.py`](validate_enclosure.py).

## Overall Envelope

| Metric | `usbc_horiz_52x26_prod` | `usbc_vert_40x26_prod` | `Treddy H` (ref) | `Treddy I` (ref) |
| :--- | :---: | :---: | :---: | :---: |
| **PCB size** | **`60.0 × 26.0 × 1.60 mm`** | `52.0 × 26.0 × 1.60 mm` | `52.0 × 16.2 × 1.20 mm` | `90.0 × 18.8 × 1.20 mm` |
| **Outer enclosure (`L × W × H`)** | **`62.80 × 28.80 × 17.10 mm`** | `54.80 × 28.80 × 17.10 mm` | `54.8 × 19.3 × 20.9 mm` | `92.8 × 21.7 × 17.1 mm` |
| **Bounding volume** | **`30.93 cm³`** | `26.99 cm³` | `22.10 cm³` | `34.44 cm³` |
| **Walls (`X / Y0 / Y1`)** | `1.20 / 1.20 / 1.20 mm` (symmetric) | `1.20 / 1.20 / 1.20 mm` | `1.2 / 1.5 / 1.2 mm` | `1.2 / 1.5 / 1.2 mm` |
| **Floor / Ceiling** | `1.20 mm / 1.20 mm` | `1.20 mm / 1.20 mm` | `1.20 mm / 1.20 mm` | `1.20 mm / 1.20 mm` |
| **Top surface** | **Solid top + two 1.40 mm optical bores** (`LED1`/`LED2`) | Top USB-C well | 100% solid unbroken top | 100% solid unbroken top |
| **Snap-fit joints** | `4.00 mm` lap joint, `2×2` Y-wall snaps | `4.00 mm` lap, `2×2` Y snaps | `4.0 mm` lap, `2×2` Y snaps | `4.0 mm` lap, `3×2` Y snaps |

## Flush Side-Entry USB-C (`J3` `TYPE-C-31-M-12`)

* **J3 center & mouth:** `X = 20.50 mm`, front `F.Fab` mouth at `Y = 27.37 mm` — dead flush with the `27.40 mm` outer South wall (`gap 0.20 + wall_y1 1.20 = 1.40 mm`).
* **South-wall pill slot:** `9.34 × 3.66 mm` (`R1.45` stadium) with `0.30 mm` 45° outer mouth chamfer, centered at `z = 4.83 mm` (`z = 3.00 .. 6.66 mm`, wholly below the `zl = 7.30 mm` waist seam) and closed cleanly by the support-free `usb_lid_tab()` upper tongue.

## Optical & Connector Features

* **Flush RJ45 mouths (`CONSOLE` / `MOTOR`):** `15.60 × 12.75 mm` openings in both `1.20 mm` X end walls (`0.20 mm` radial gap + `1.20 mm` wall = `1.40 mm`, dead flush with `MJ56881` `-1.40 mm` overhang).
* **Horizontally aligned LED light pipes (`LED1` / `LED2`):** Two straight `0°` vertical `2.40 mm` OD / `1.40 mm` ID chimney tubes starting at `z = 6.00 mm` directly over **`LED1` (`28.00, 5.20`)** and **`LED2` (`32.00, 5.20`)**, symmetric above `"Treddy"` (`X = 30.00`).
* **Engraved labels:** `0.40 mm` deep `Quicksand Bold` (`"Treddy"`, `"CONSOLE"` `-90°`, `"MOTOR"` `+90°`; no `"USB-C"` label), keeping `0.80 mm` solid plastic behind every glyph.

## Recommended 3D Printing Settings

* **Material:** PETG or ABS (matte charcoal / slate PETG recommended). Plastic only — internal 2.4 GHz ceramic chip antenna `J4` requires non-conductive housing.
* **Orientation:** Print [`treddy_base.stl`](treddy_base.stl) (`2,826 mm³`, `1,088` tris, closed manifold) floor-down and [`treddy_lid.stl`](treddy_lid.stl) (`3,909 mm³`, `12,964` tris, closed manifold) ceiling-down (already pre-oriented via `part="lid_print"`).
* **Supports:** **None (`0` supports)**. All overhangs (snap ramps, lap feet, bevels) are 45° or short bridged spans.
* **Nozzle / Layer height:** `0.4 mm` nozzle, `0.15 mm` or `0.20 mm` layer height, `3` perimeters / `100%` infill for `1.2 mm` walls.
