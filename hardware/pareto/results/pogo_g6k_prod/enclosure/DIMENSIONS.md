# Treddy (`pogo_g6k_prod`, Option A) Enclosure Dimensions

Parametric MJF `PA12-HP` Nylon / FDM snap-fit sealed enclosure (`>= 1.00 mm` minimum wall thickness across all perimeter walls, lap-joint half-walls, LED chimneys, and label backing) for `hardware/pareto/results/pogo_g6k_prod/board.kicad_pcb` (`73.0 × 16.2 × 1.60 mm` 4-layer single-sided `F.Cu` ENIG inline stick with dead-centered `MJ56881` RJ45s at `Y = 8.10 mm = W / 2`, onboard Johanson `2450AT18A0100001E` ceramic chip antenna `J4`, `G6K-2F-Y-TR DC5` relay `K1`, aligned `LED1`/`LED2` light pipes, and bare `B.Cu` `TC2030-IDC-NL` Tag-Connect pads — no USB-C cutout).

All numbers are locked to `../board.kicad_pcb` by [`sync_scad.py`](sync_scad.py) and CSG-verified by [`validate_enclosure.py`](validate_enclosure.py).

## Overall Envelope

| Metric | `pogo_g6k_prod` (MJF Nylon `>=1.0mm`) | `pogo_g6k_prod` (Off-Center Box) | `usbc_horiz_52x26_prod` (prior) | `Treddy I` (ref) |
| :--- | :---: | :---: | :---: | :---: |
| **PCB size** | **`73.0 × 16.2 × 1.60 mm`** (`1,183 mm²`) | `52.0 × 23.0 × 1.60 mm` (`1,196 mm²`) | `60.0 × 26.0 × 1.60 mm` (`1,560 mm²`) | `75.0 × 22.0 × 1.20 mm` (`1,650 mm²`) |
| **Outer enclosure (`L × W × H`)** | **`78.10 × 21.30 × 17.85 mm`** | `55.40 × 26.40 × 17.10 mm` | `62.80 × 28.80 × 17.10 mm` | — |
| **Bounding volume** | **`29.69 cm³`** | `25.01 cm³` | `30.93 cm³` | — |
| **RJ45 centering (`Y`)** | **`8.10 mm` (`100%` centered = `W / 2`)** | `8.10 mm` (`3.40 mm` off-center) | `13.00 mm` | `11.00 mm` |
| **Walls (`X / Y0 / Y1`)** | **`2.20 / 2.20 / 2.20 mm`** (`1.00 mm` lap half-walls) | `1.35 / 1.35 / 1.35 mm` | `1.20 / 1.20 / 1.20 mm` | `1.2 / 1.5 / 1.2 mm` |
| **PCB-to-wall / lap gap** | `0.35 mm` PCB gap / `0.20 mm` MJF lap gap | `0.35 mm` / side | `0.20 mm` / side | `0.20 mm` / side |
| **Under-board space** | `0.40 mm` (single-sided `F.Cu` assembly) | `0.40 mm` | `0.40 mm` | — |
| **Top headroom (`+10%` PCB tol.)** | `13.05 mm` (`+0.39 mm` RJ45 & `+0.08 mm` foot @ `1.76 mm` PCB) | `12.70 mm` | `12.70 mm` | — |
| **Floor / Ceiling** | **`1.40 mm / 1.40 mm`** (`1.05 mm` solid behind labels) | `1.20 mm / 1.20 mm` | `1.20 mm / 1.20 mm` | `1.20 mm / 1.20 mm` |
| **Top surface** | **Sealed solid shell + two `1.20 mm` optical bores** (`1.00 mm` chimney walls) | Sealed solid shell + two `1.40 mm` bores | Top + side USB-C slot | Side USB-C slot |
| **Snap-fit joints (poka-yoke)** | `4.00 mm` lap, `0.45 mm`/side snap, asymmetric `snap_x = [16.1, 51.2]` (`5.7 mm` anti-reversal offset) | `4.00 mm` lap, `2×2` Y snaps | `4.00 mm` lap, `2×2` Y snaps | `4.0 mm` lap, `3×2` Y snaps |

## Optical & Connector Features

* **Dead-centered RJ45 mouths (`CONSOLE` / `MOTOR`):** Centered at `Y = 8.10 mm = board_w / 2` (`j1_yc = j2_yc = 8.10`), opening `15.90 × 13.10 mm` apertures in both `2.20 mm` X end walls (`0.35 mm` radial gap matching the PCB cavity gap) inside a **`21.30 mm`-wide** inline shell (`3.0 mm` narrower than a US Quarter).
* **Asymmetric anti-reversal snap poka-yoke:** `snap_x = [16.1, 51.2]` (`5.7 mm` off mirror symmetry) makes it physically impossible to snap the lid on backwards (`CONSOLE`/`MOTOR` engravings and `LED1`/`LED2` light pipes can only latch in the true orientation).
* **Sealed South & North walls:** Bluetooth-only + bare `B.Cu` `TC2030-IDC-NL` Tag-Connect eliminates the USB-C connector and shell cutout completely.
* **Horizontally aligned LED light pipes (`LED1` / `LED2`):** Two straight `0°` vertical `3.20 mm` OD / `1.20 mm` ID chimney tubes (`1.00 mm` radial wall, `58.60 mm³` solid each) directly over **`LED1` (`56.15, 2.20`)** and **`LED2` (`59.55, 2.20`)**.
* **Engraved labels:** `0.35 mm` deep `Quicksand Bold` (`"Treddy"` centered at `(36.50, 8.10)`, `"CONSOLE"` `-90°`, `"MOTOR"` `+90°`), keeping `1.05 mm` solid nylon behind every glyph.

## CSG & Print Summary

* [`treddy_base.stl`](treddy_base.stl): closed manifold, `3,814 mm³`, `956` triangles (`9` bottom ledges).
* [`treddy_lid.stl`](treddy_lid.stl): closed manifold (pre-rotated ceiling-down via `part="lid_print"`), `6,007 mm³`, `12,772` triangles (`7` lid feet).
* **CSG interference probes:** `0.000 mm³` intersection across board, all top components, bare bottom pads, both RJ45 plug envelopes/mouths, both LED beams, and base-vs-lid.
* **Recommended print process:** **MJF `PA12-HP Nylon` (Dyed Black)** via JLC3DP (`>= 1.00 mm` minimum wall thickness verified across all structural features) or support-free FDM PETG/ABS (`0.4 mm` nozzle, `0.15–0.20 mm` layer height, `3` perimeters).
