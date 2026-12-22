# Treddy (CouplerTap Rev H) enclosure

Source: `treddy_case.scad` (board coordinates; origin = board outline corner, +Y
toward the USB-C edge, Z = 0 at the outside of the floor). Parts: `treddy_base.stl`
(as modelled, floor down) and `treddy_lid.stl` (already flipped, ceiling down,
ready to slice). Regenerate and check with:

```bash
/usr/bin/python3 sync_scad.py [--pcb PATH]
/usr/bin/python3 validate_enclosure.py [--pcb PATH] [--write-stl]
```

Both scripts default to `../kicad/Treddy.kicad_pcb` (accepting `--pcb` or
`--board`), read the board through `pcbnew`, render with the pinned OpenSCAD
docker image (`openscad/openscad@sha256:147e48525bec392bcf628d7a6d5ea4ccac71b16251952328f86e1061cbf47c37`),
and print one `PASS`/`FAIL` line per probe (exit status 1 on any `FAIL`).
`treddy_render.scad` + `mj56881.stl` are picture-only (for the PNGs); the
printable STLs need neither.

**Status: modelled fit only (validated on the final 52.0 mm Rev H PCB).** Nothing here
has been printed or fitted to a real board. Component heights are datasheet-class
estimates (see Assumptions).

## Result (at `board_l = 52.0 mm`; parametric in `board_l`)

| Item | Rev H (52.0 mm PCB) | Rev G (61.0 mm PCB) |
|---|---|---|
| Outer | **54.80 x 19.30 x 20.60 mm** (`(board_l + 2.80) x 19.30 x 20.60`) | 64.40 x 19.60 x 21.60 mm |
| Bounding volume | **21.787 cm^3** (-20.1% vs Rev G) | 27.265 cm^3 |
| Cavity | 52.40 x 16.60 mm; 4.3 under the board, 12.7 above it | 61.40 x 16.60 mm; 4.3 under, 12.7 above |
| End walls (`wall_x`) | **1.2 mm** (`+ 0.2 mm` gap = `1.40 mm` -> flush with RJ45 mouths) | 1.5 mm |
| Long walls (`wall_y0` / `wall_y1`) | **1.5 mm** (`Y=0` antenna/pigtail) / **1.2 mm** (`Y=16.2` USB-C) | 1.5 mm / 1.5 mm |
| Floor / ceiling (`floor_t` / `ceil_t`) | **1.2 mm** / **1.2 mm** | 1.5 mm / 1.5 mm |
| Base / lid print height | 10.80 / **15.62 mm** (split 4.1 mm above board top; `0.8 mm` 45° outer chamfers + `0.3 mm` V-groove seam; lid tab extends to Z=3.87; `rotate([180,0,0])` print) | 11.50 / 14.10 mm |
| Print clearance (`gap`) | 0.2 mm everywhere (lap, jacks, USB-C radial pill, X and Y) | 0.2 mm |
| Closure | Lap joint (`0.50 mm` X/`Y=16.2` halves, `0.65 mm` `Y=0` halves) + 4 snap bumps (2 per long wall). No screws | Lap (`0.65 mm` halves) + 4 snap bumps |
| Material | PETG or ABS; the bumps flex ~0.3 mm, PLA will crack. No metal or conductive filament (antenna inside) | PETG or ABS |

Why walls thin asymmetrically (to the printability floor checked by `validate_enclosure.py`):
- **`wall_x = 1.2 mm`**: matches `JACK_X = 8.02` (`1.40 mm` overhang - `0.2 mm` gap = `1.20 mm`) so J1/J2 mouths sit flush with the outer end faces; `0.50 mm` lap halves stay >= 1 perimeter.
- **`wall_y0 = 1.5 mm`**: keeps `0.40 mm` (one 0.4 mm nozzle line) behind the `1.1 mm` W.FL pigtail groove (`d = 1.13 mm` cable centered at `Y = -0.72`).
- **`wall_y1 = 1.2 mm`**: no antenna/groove on the USB-C side; `0.50 mm` lap halves.
- **`floor_t = 1.2 mm`**: symmetric with ceiling; keeps `0.80 mm` (4 × 0.2 mm layers) behind the `0.4 mm` bottom labels and a **`2.04 mm`** solid lip below the flush USB-C pill slot.
- **`ceil_t = 1.2 mm`**: keeps `0.80 mm` (4 x 0.2 mm layers) under the `0.4 mm` top labels.

## Board data used (from `hardware/TreddyH/kicad/Treddy.kicad_pcb`)

| Item | Value |
|---|---|
| Outline | `52.00 x 16.20 mm`, `1.20 mm` thick (6-layer POFV) |
| J1 (CONSOLE) / J2 (MOTOR) | MJ56881 mouth `1.40 mm` past `X=0` / `X=52.0` (`jack_front = -1.40`), centre `Y=8.10`; body `12.95 deep x 15.2 wide x 12.5 high` |
| J3 USB-C | bottom face, centre `X=27.65`, shell front **`Y=17.60`** (`1.40 mm` overhang flush with outer wall), shell `8.94 x 7.35 x 3.26` (`R1.25` ends) |
| LED1 / LED2 | **`(35.50, 2.10)` / `(38.50, 2.10)`**, face up, inline parallel to north edge (`3.00 mm` pitch) |
| SW1 RST / SW2 BOOT | bottom face, plunger centres `(23.50, 2.00)` / `(28.50, 2.00)`; `1.6 mm` high |
| U1 | bottom face, body `X 0.05..15.45`, `Y 0.40..15.80`; W.FL marker at `(12.25, 2.00)` |
| Mounting holes | none |

## Openings

| Opening | Size | Notes |
|---|---|---|
| RJ45, both ends | `15.6 wide x 12.75 high` (`Z 6.65..19.40`, i.e., `zbt - 0.05 .. zc`), centred `Y=8.10` | Because J1/J2 mouths are flush with the outer end walls (`-1.40`), the front `1.40 mm` of the `15.2 x 12.5 mm` jack body passes through the `1.2 mm` end wall; `15.6 x 12.75` clears the full body (`0.2 mm` gap on sides and above) as well as the plug + latch envelope |
| USB-C, `Y=16.2` wall | **`9.34 wide x 3.66 high` pill (`R1.45`)**, `X 22.98..32.32`, `Z 2.04..5.70` + `0.35 mm` outer lead-in bevel (open-top base U-slot + lid pill-arch tab) | Flush `8.94 x 3.26` (`R1.25`) metal shell exits the `Y=17.60` outer wall (`0.2 mm` uniform radial gap); cable overmold (`12.35 x 6.5`) stops outside the case. Base cuts an open-top U-slot so the overhanging PCB drops in straight down, closed from above by `usb_lid_tab()` (curved `R1.45` shoulders hugging the USB-C shell down to `Z=4.99` at the sides); **`2.04 mm`** solid lip remains below |
| Button holes, floor | `2.4 mm` dia at `(23.50, 2.00)` and `(28.50, 2.00)` | See Button access |
| LEDs | One merged inline block (two `2.4 mm` OD tubes) with two `1.5 mm` bores at `(35.50, 2.10)` and `(38.50, 2.10)`, from `1.2 mm` above the board to the top face | `0.45 mm` radial wall around each `1.5 mm` bore; `2.4 mm` OD (`38.50 + 1.20 = 39.70`) clears `J2` (`40.405`). Print natural or white for a diffuse pipe |
| Vents | none | |

## Button access

* Hole `2.4 mm` through the `1.2 mm` floor, continued by a guide tube (`3.8 mm` OD,
  `2.4 mm` bore, `0.7 mm` wall) rising to **z = 3.40**, which is **2.2 mm above the
  floor** and **0.5 mm short of the switch** (plunger tip `z = 5.5 - 1.6 = 3.90`).
* **Plunger recess below the outer floor surface: 3.90 mm** (`3.40 mm` bore plus
  the `0.5 mm` gap). A `2.0 mm` pen tip or paperclip fits the `2.4 mm` bore with
  `0.2 mm` radial play and reaches the plunger; a fingertip cannot.
* The board cannot be pushed onto the switch plunger: the tube ring (`2.4..3.8`)
  meets the switch body, not the `1.5 mm` plunger, after `0.5 mm` of travel.
* Labels `"RST"` (left of SW1) and `"BOOT"` (right of SW2), Quicksand Bold `1.9 mm`,
  engraved `0.4 mm` into the outside floor face (`0.80 mm` solid floor remains),
  reading normally looking at the bottom with CONSOLE left and USB-C up
  (see `treddy_enclosure_bottom.png`).

## Board retention

Captured by PCB edges (checked against the board's own footprint boxes with `0.15 mm`
margin, and by CSG against the component envelopes):

* **Ledges** (base, under the board, `0.7 mm` overlap, top at `zb0 = 5.50`):
  - `Y=0` edge: `X 15.7..20.8`, `31.2..37.1`, `46.3..51.4`
  - `Y=16.2` edge: `X 15.7..22.9`, `32.4..34.2`, `36.0..39.3`, `41.1..43.9`, `49.1..51.4`
  - (`X=0` end is covered by `U1`, `0.3 mm` above the floor; `X=52.0` end is covered by `C6/L1/R1/D3`.)
* **Feet** (lid, `0.1 mm` above the board top at `z1 = 6.80`, 45-degree gusset, no supports):
  - `Y=0` edge: `X 16.3..19.7`
  - `Y=16.2` edge: `X 15.9..19.9`, `32.6..34.6` (`sync_scad.py` excludes the `9.34 mm` USB-C slot span on `y1`).
* Ceiling `0.2 mm` above the jack tops (`12.7 mm` over `board`) acts as a lift backstop.

## Antenna

* FPC pocket on the **inside of the `Y=0` long wall**, `X 3.0..38.0`, `Z 11.9..17.9`
  (`5.2..11.2` above the board), `0.4 mm` deep into the `1.5 mm` lid wall (`1.1 mm`
  backing remains): fits a **35 x 6 mm** FPC antenna, clear of the inline light-pipe block.
* Pigtail: W.FL connector at `(12.25, 2.00)` under `U1`. The `1.13 mm` coax leaves
  toward `-Y` at `z = 2.3` (middle of the `4.0 mm` budget), crosses the board edge
  below the PCB, and climbs a `2.0 mm` wide groove at `X = 12.25` (`1.1 mm` deep in
  the `1.5 mm` base/lid wall -> `0.40 mm` backing; `0.3 mm` in the `0.65 mm` lap
  tongue -> `0.35 mm` backing; notch through the lid skirt) to the antenna.

## Labels

Lid top, engraved `0.4 mm` (`0.80 mm` solid ceiling remains), Quicksand Bold from
`../../../kotlin/app/src/main/res/font/quicksand_bold.ttf`: `"Treddy"` (size `4.4`,
dead-centered at `X = board_l / 2 = 26.0`), `"CONSOLE"` (size `1.75`, `X = 6.2`), and `"MOTOR"`
(size `1.75`, `X = board_l - 6.2 = 45.8`), clear of the inline LED light-pipe bores.

## Validated (by `validate_enclosure.py --write-stl`)

* Ran against `hardware/TreddyH/kicad/Treddy.kicad_pcb` (`52.00 x 16.20 x 1.20 mm`, 94 footprints) with `--write-stl`:
  - `treddy_base.stl`: closed manifold, `2537 mm^3`, 6242 triangles, 0 OpenSCAD warnings.
  - `treddy_lid.stl`: closed manifold, `2734 mm^3`, 12664 triangles, 0 OpenSCAD warnings (`rotate([180,0,0])` true chirality).
  - Outer size verified: `54.80 x 19.30 x 20.60 mm`.
  - All wall/floor/ceiling thickness columns verified (`Y=0`: `1.50 mm`, `Y=16.2`: `1.20 mm`, `X=0`: `1.20 mm`, `X=52.0`: `1.20 mm`, `floor`: `1.20 mm`, `ceiling`: `1.20 mm`).
  - All CSG clearances empty (`0.000 mm^3`): top/bottom components, PCB, J1/J2 plug envelopes and apertures, flush USB-C pill slot (`R1.25` shell) and external overmold envelope, LED1/LED2 beams, SW1/SW2 2.0 mm tools, FPC antenna, W.FL pigtail, and base-vs-lid. All positive probes (ledges, feet, light pipes, guide tubes, negative control) pass.

## Regenerating PNGs (pinned OpenSCAD docker image)

```bash
IMG="openscad/openscad@sha256:147e48525bec392bcf628d7a6d5ea4ccac71b16251952328f86e1061cbf47c37"
REPO="$(git rev-parse --show-toplevel)"
run_scad() {
  docker run --rm --init --user "$(id -u):$(id -g)" -e HOME=/tmp \
    -v "${REPO}:/w" -w /w/hardware/TreddyH/enclosure "$IMG" \
    xvfb-run -a -s "-screen 0 1400x900x24" openscad "$@"
}
run_scad --render -D 'part="none"' -D 'mode="closed"' --imgsize=1400,900 --camera=26.0,8.1,10.3,55,0,35,125 -o treddy_enclosure_top.png treddy_render.scad
run_scad --render -D 'part="none"' -D 'mode="closed"' --imgsize=1400,900 --camera=26.0,8.1,10.3,235,0,0,125 -o treddy_enclosure_bottom.png treddy_render.scad
run_scad -D 'part="none"' -D 'mode="open"' --imgsize=1400,900 --camera=26.0,8.1,10.3,55,0,35,125 -o treddy_enclosure_open.png treddy_render.scad
run_scad -D 'part="none"' -D 'mode="section"' --imgsize=1400,900 --projection=o --camera=26.0,14.2,9.0,90,0,0,125 -o treddy_enclosure_section.png treddy_render.scad
```

## Assumptions / not validated

* **Part heights are estimates**: jacks `12.5` (datasheet), `K1` `5.2`, `J3` `3.26`,
  `U1 + W.FL plug + cable bend` `4.0` (the budget), `L1` `2.0`, `C1/C6` `1.8`,
  switches `1.6`, every other top/bottom part `1.2`. Measure the built board.
* **W.FL**: position is the footprint marker; plug height, exit direction (`-Y`),
  and bend radius are assumed.
* Switch plunger travel is not modelled (`0.5 mm` tube gap assumes B3U travel < `0.5 mm`).
* **RF**: antenna is `0.2 mm` from the board edge; no detuning check. RSSI survey needed.
* Snap strength, `0.50 mm` lap-half flex, `0.40 mm` pigtail groove backing, and `usb_lid_tab()` fit are untested on a physical print.
