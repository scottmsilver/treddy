# Treddy (`pogo_g6k_prod`, Option A) Enclosure Dimensions

Parametric support-free FDM snap-fit sealed enclosure for `hardware/pareto/results/pogo_g6k_prod/board.kicad_pcb` (`52.0 × 23.0 × 1.60 mm` 4-layer single-sided `F.Cu` assembly with onboard ceramic chip antenna `J4`, off-center flush `MJ56881` RJ45s, `G6K-2F-Y-TR DC5` relay `K1`, aligned `LED1`/`LED2` light pipes, and bare `B.Cu` `TC2030-IDC-NL` Tag-Connect pads — no USB-C cutout).

All numbers are locked to `../board.kicad_pcb` by [`sync_scad.py`](sync_scad.py) and CSG-verified by [`validate_enclosure.py`](validate_enclosure.py).

## Overall Envelope

| Metric | `pogo_g6k_prod` (Option A, 4L 1-Side) | `usbc_horiz_52x26_prod` (prior) | `Treddy I` (ref) |
| :--- | :---: | :---: | :---: |
| **PCB size** | **`52.0 × 23.0 × 1.60 mm`** (`1,196 mm²`) | `60.0 × 26.0 × 1.60 mm` (`1,560 mm²`) | `75.0 × 22.0 × 1.20 mm` (`1,650 mm²`) |
| **Outer enclosure (`L × W × H`)** | **`55.40 × 26.40 × 17.10 mm`** | `62.80 × 28.80 × 17.10 mm` | — |
| **Bounding volume** | **`25.01 cm³`** | `30.93 cm³` | — |
| **Walls (`X / Y0 / Y1`)** | `1.35 / 1.35 / 1.35 mm` (symmetric) | `1.20 / 1.20 / 1.20 mm` | `1.2 / 1.5 / 1.2 mm` |
| **PCB-to-wall gap** | `0.35 mm` / side (`±0.20 mm` outline clearance) | `0.20 mm` / side | `0.20 mm` / side |
| **Under-board space** | `0.40 mm` (single-sided `F.Cu` assembly) | `0.40 mm` | — |
| **Floor / Ceiling** | `1.20 mm / 1.20 mm` (`0.80 mm` solid behind labels) | `1.20 mm / 1.20 mm` | `1.20 mm / 1.20 mm` |
| **Top surface** | **Sealed solid shell + two `1.40 mm` optical bores** (`LED1`/`LED2`) | Top + side USB-C slot | Side USB-C slot |
| **Snap-fit joints** | `4.00 mm` lap joint, `2×2` Y-wall snaps (`snap_x = [13.0, 39.0]`) | `4.00 mm` lap, `2×2` Y snaps | `4.0 mm` lap, `3×2` Y snaps |

## Optical & Connector Features

* **Off-center flush RJ45 mouths (`CONSOLE` / `MOTOR`):** Centered at `Y = 8.10 mm` (`j1_yc = j2_yc = 8.10`), opening `15.60 × 12.75 mm` apertures in both `1.35 mm` X end walls (`0.35 mm` radial gap + `1.35 mm` wall = `1.70 mm`, flush with `-1.40 mm` jack overhang).
* **Sealed South & North walls:** Bluetooth-only + bare `B.Cu` `TC2030-IDC-NL` Tag-Connect eliminates the USB-C connector and shell cutout completely.
* **Horizontally aligned LED light pipes (`LED1` / `LED2`):** Two straight `0°` vertical `2.40 mm` OD / `1.40 mm` ID chimney tubes (`24.52 mm³` solid each) directly over **`LED1` (`30.00, 2.20`)** and **`LED2` (`34.00, 2.20`)**.
* **Engraved labels:** `0.40 mm` deep `Quicksand Bold` (`"Treddy"`, `"CONSOLE"` `-90°`, `"MOTOR"` `+90°`), keeping `0.80 mm` solid plastic behind every glyph.

## CSG & Print Summary

* [`treddy_base.stl`](treddy_base.stl): closed manifold, `2,409 mm³`, `956` triangles.
* [`treddy_lid.stl`](treddy_lid.stl): closed manifold (pre-rotated ceiling-down via `part="lid_print"`), `3,435 mm³`, `12,796` triangles.
* **CSG interference probes:** `0.000 mm³` intersection across board, all top components, bare bottom pads, both RJ45 plug envelopes/mouths, both LED beams, and base-vs-lid.
* **Recommended FDM settings:** PETG or ABS (plastic only, internal 2.4 GHz chip antenna `J4`), `0` supports, `0.4 mm` nozzle, `0.15–0.20 mm` layer height, `3` perimeters.
