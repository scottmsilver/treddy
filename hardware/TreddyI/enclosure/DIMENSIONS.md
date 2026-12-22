# Treddy (CouplerTap Rev I) enclosure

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

**Status: modelled fit only (validated on the final 90.0 mm single-sided `F.Cu` Rev I PCB).** Nothing here
has been printed or fitted to a real board. Component heights are datasheet-class
estimates (see Assumptions).

## Result (at `board_l = 90.0 mm`; parametric in `board_l`)

| Item | Rev I (90.0 mm single-sided `F.Cu` PCB) | Rev H (52.0 mm double-sided PCB) |
|---|---|---|
| Outer | **92.80 x 21.30 x 17.10 mm** (`(board_l + 2.80) x 21.30 x 17.10`) | 54.80 x 19.30 x 20.60 mm |
| Bounding volume | **33.801 cm^3** (3.50 mm thinner in Z) | 21.787 cm^3 |
| Cavity | 90.40 x 18.60 mm; 0.4 under bare `B.Cu`, 12.7 above `F.Cu` | 52.40 x 16.60 mm; 4.3 under, 12.7 above |
| End walls (`wall_x`) | **1.2 mm** (`+ 0.2 mm` gap = `1.40 mm` recess outside `0.0 mm` flush RJ45 mouths) | 1.2 mm (`-1.40 mm` overhang flush) |
| Long walls (`wall_y0` / `wall_y1`) | **1.5 mm** (`Y=0` antenna/pigtail) / **1.2 mm** (`Y=18.2` USB-C) | 1.5 mm / 1.2 mm |
| Floor / ceiling (`floor_t` / `ceil_t`) | **1.2 mm** flat floor / **1.2 mm** ceiling | 1.2 mm / 1.2 mm |
| Base / lid print height | **7.30 / 13.80 mm** (split 4.1 mm above `F.Cu`; `0.8 mm` 45° outer chamfers + `0.3 mm` V-groove seam; lid tab extends to Z=4.83; `rotate([180,0,0])` print) | 10.80 / 15.62 mm |
| Print clearance (`gap`) | 0.2 mm everywhere (lap, jacks, USB-C radial pill, X and Y) | 0.2 mm |
| Closure | Lap joint (`0.50 mm` X/`Y=18.2` halves, `0.65 mm` `Y=0` halves) + 6 snap bumps (3 per long wall at `X = 19.8, 55.8, 73.8`). No screws | Lap + 4 snap bumps |
| Material | PETG or ABS; the bumps flex ~0.3 mm, PLA will crack. No metal or conductive filament (antenna inside) | PETG or ABS |

Why walls and Z stackup size as they do (checked by `validate_enclosure.py`):
- **`under = 0.4 mm`**: `B.Cu` carries zero populated components (only bare unpopulated test pads `TP1..TP13`), so `0.4 mm` gives solder-mask / pad clearance over the flat `1.2 mm` floor — cutting overall case height by `3.50 mm` vs Rev H (`17.10` vs `20.60 mm`).
- **`wall_x = 1.2 mm`**: `0.50 mm` lap halves (`>= 1` perimeter); `J1`/`J2` mouths (`jack_front = 0.00`) sit recessed `1.40 mm` behind the outer end faces.
- **`wall_y0 = 1.5 mm`**: keeps `0.40 mm` (one 0.4 mm nozzle line) behind the `1.1 mm` W.FL pigtail groove (`d = 1.13 mm` cable centered at `Y = -0.72`).
- **`wall_y1 = 1.2 mm`**: no antenna/groove on the South USB-C side; `0.50 mm` lap halves.
- **`floor_t = 1.2 mm`**: flat `1.2 mm` floor with no bottom holes or component pockets (`>= 0.80 mm` solid plastic floor).
- **`ceil_t = 1.2 mm`**: keeps `0.80 mm` (4 x 0.2 mm layers) under the `0.4 mm` top labels.

## Board data used (from `hardware/TreddyI/kicad/Treddy.kicad_pcb`)

| Item | Value |
|---|---|
| Outline | `90.00 x 18.20 mm`, `1.60 mm` thick (4-layer Green HASL, single-sided `F.Cu` assembly) |
| J1 (CONSOLE) / J2 (MOTOR) | `F.Cu`, MJ56881 mouth flush with PCB edges `X=0.00` / `X=90.00` (`jack_front = 0.00`), centre `Y=9.10`; body `12.95 deep x 15.2 wide x 12.5 high` |
| J3 USB-C | **`F.Cu`** (top face), centre `X=37.00`, shell front **`Y=18.20`** (`0.0 mm` overhang, recessed `1.40 mm` inside South outer wall), shell `8.94 x 7.35 x 3.26` (`R1.25` ends) |
| LED1 / LED2 | **`F.Cu`**, **`(15.10, 1.50)` / `(18.60, 1.50)`**, face up, inline parallel to north edge (`3.50 mm` pitch) |
| SW1 RST / SW2 BOOT | **`F.Cu`** (top face), plunger centres `(17.10, 6.95)` / `(20.80, 6.95)`; `1.6 mm` high |
| U1 | **`F.Cu`** (top face), body `X 45.90..61.30`, `Y 0.35..15.75`; W.FL marker at `(49.10, 1.95)` |
| B.Cu | Flat underside with bare test pads `TP1..TP13` only (`0` populated parts) |
| Mounting holes | none |

## Openings

| Opening | Size | Notes |
|---|---|---|
| RJ45, both ends | `12.8 wide x 11.0 high` (`Z 4.60..15.60`, i.e., `zbt + 1.4 .. zbt + 12.4`), centred `Y=9.10` | Recessed `1.40 mm` behind the outer end walls (`jack_front = 0.00`), so the `1.2 mm` end wall frames the `15.2 x 12.5` jack face while clearing the full MJ56881 aperture (`12.4 x 7.4` + latch slot to `12.1`) and plug + latch envelope (`11.7` wide) |
| USB-C, `Y=18.2` South wall | **`9.34 wide x 3.66 high` pill (`R1.45`)**, `X 32.33..41.67`, `Z 3.00..6.66` + **`0.40 mm` outer lead-in bevel** (open-top base U-slot + lid pill-arch tab) | Top-mounted `J3` shell (`8.94 x 3.26`, `R1.25`) is recessed flush with the PCB edge (`Y=18.20`); the pill cutout + `0.40 mm` outer bevel admits the USB-C plug through the `1.2 mm` South wall (`Y=18.40..19.60`), closed from above by `usb_lid_tab()` (`Z=4.83..7.30`); **`3.00 mm`** solid wall remains below |
| Button holes, **top lid** | `2.4 mm` dia at `(17.10, 6.95)` and `(20.80, 6.95)` | See Button access |
| LEDs | One merged inline block (two `2.4 mm` OD tubes) with two `1.5 mm` bores at `(15.10, 1.50)` and `(18.60, 1.50)`, from `1.2 mm` above `F.Cu` (`Z=4.40`) to the top face | `0.45 mm` radial wall around each `1.5 mm` bore; clears `J1` (`X <= 12.92`), `R11/R12` (`Y >= 2.71`), and `SW1` guide tube (`Y >= 5.05`). Print natural or white for a diffuse pipe |
| Vents | none | |

## Button access (top lid)

* Hole `2.4 mm` through the `1.2 mm` ceiling (`zc = 15.90 .. z_top = 17.10`), continued downward by a guide tube (`3.8 mm` OD, `2.4 mm` bore, `0.7 mm` wall) stopping at **`z = 5.30`**, which is **`0.5 mm` above the switch plunger** (`sw_tip = 3.20 + 1.60 = 4.80`) and `2.10 mm` above `F.Cu`.
* **Plunger recess below the outer lid top surface: `12.30 mm`** (`11.80 mm` bore plus the `0.5 mm` gap). A `2.0 mm` pen tip or paperclip fits the `2.4 mm` bore with `0.2 mm` radial play and reaches the plunger; a fingertip cannot.
* The lid cannot push onto the switch plunger: the tube ring (`2.4..3.8 mm`) meets the switch body, not the `1.5 mm` plunger, after `0.5 mm` of travel.
* Labels `"RST"` (left of `SW1` at `X=15.10, Y=6.95`) and `"BOOT"` (right of `SW2` at `X=22.80, Y=6.95`), Quicksand Bold `1.6 mm`, engraved `0.4 mm` into the top lid face (`0.80 mm` solid ceiling remains).

## Board retention

Captured by PCB edges (checked against the board's own footprint boxes with `0.15 mm` margin, and by CSG against the component envelopes):

* **Ledges** (base, under the flat `B.Cu` board underside, `0.7 mm` overlap, top at `zb0 = 1.60`):
  - `Y=0` edge: `X 0.6..12.6`, `39.0..51.0`, `77.4..89.4`
  - `Y=18.2` edge: `X 0.6..12.6`, `39.0..51.0`, `77.4..89.4`
  - `X=0` edge: `Y 2.6..15.6`
  - `X=90.0` edge: `Y 2.6..15.6`
* **Feet** (lid, `0.1 mm` above `F.Cu` at `z1 = 3.30`, 45-degree gusset, no supports):
  - `Y=0` edge: `X 0.6..13.3`, `20.4..22.6`, `43.6..45.6`, `76.8..89.4`
  - `Y=18.2` edge: `X 1.9..14.9`, `21.3..22.9`, `29.9..32.0`, `42.0..45.5`, `61.1..63.0`, `76.2..89.2` (`sync_scad.py` excludes the `9.34 mm` USB-C slot span on `y1`).
* Ceiling `0.2 mm` above the jack tops (`12.7 mm` over `F.Cu`) acts as a lift backstop.

## Antenna

* FPC pocket on the **inside of the `Y=0` North lid wall**, `X 40.0..75.0`, `Z 8.40..14.40` (`5.2..11.2 mm` above `F.Cu`, above `zl = 7.30` and `K1` top `Z = 8.40`), `0.4 mm` deep into the `1.5 mm` lid wall (`1.1 mm` backing remains): fits a **35 x 6 mm** FPC antenna, clear of `J1`, `J2`, and the `LED1/LED2` light-pipe block.
* Pigtail: W.FL connector at `(49.10, 1.95)` on `F.Cu` (`U1`). The `1.13 mm` coax leaves toward `-Y` at `z = zbt + 3.2 = 6.40 mm` (above `U1` top `5.60 mm`), crosses the board edge through a notch in the lid skirt, enters the `2.0 mm` wide groove at `X = 49.10` (`0.3 mm` in the `0.65 mm` base tongue inside the `5.235..7.30` lap zone, then `1.1 mm` deep in the `1.5 mm` lid wall above `zl = 7.30` -> `0.40 mm` backing) up to the antenna.

## Labels

Lid top, engraved `0.4 mm` (`0.80 mm` solid ceiling remains), Quicksand Bold from `../../../kotlin/app/src/main/res/font/quicksand_bold.ttf`:
* `"Treddy"` (size `4.4`, dead-centered at `X = board_l / 2 = 45.0, Y = 9.10`)
* `"CONSOLE"` (size `1.75`, `X = 5.6, Y = 9.10`)
* `"MOTOR"` (size `1.75`, `X = board_l - 6.2 = 83.8, Y = 9.10`)
* `"RST"` (size `1.6`, right-aligned at `X = 15.10, Y = 6.95`, left of `SW1`)
* `"BOOT"` (size `1.6`, left-aligned at `X = 22.80, Y = 6.95`, right of `SW2`)

## Validated (by `validate_enclosure.py --write-stl`)

* Ran against `hardware/TreddyI/kicad/Treddy.kicad_pcb` (`90.00 x 18.20 x 1.60 mm`, 94 footprints, 0 populated `B.Cu` parts) with `--write-stl`:
  - `treddy_base.stl`: closed manifold, `3352 mm^3`, 1152 triangles, 0 OpenSCAD warnings.
  - `treddy_lid.stl`: closed manifold, `5128 mm^3`, 18080 triangles, 0 OpenSCAD warnings (`rotate([180,0,0])` true chirality).
  - Outer size verified: `92.80 x 21.30 x 17.10 mm`.
  - All wall/floor/ceiling thickness columns verified (`Y=0`: `1.50 mm`, `Y=18.2`: `1.20 mm`, `X=0`: `1.20 mm`, `X=90.0`: `1.20 mm`, `floor`: `1.20 mm`, `ceiling`: `1.20 mm`).
  - All CSG clearances empty (`0.000 mm^3`): top `F.Cu` components, bottom `B.Cu` bare test pads (`0.2 mm` margin), PCB, `J1`/`J2` plug envelopes and apertures, `J3` USB-C pill slot (`R1.25` shell) and external overmold envelope, `LED1`/`LED2` beams, `SW1`/`SW2` `2.0 mm` tools through lid pinholes, FPC antenna, `F.Cu` W.FL pigtail, and base-vs-lid. All positive probes (8 ledges, 10 feet, 2 light pipes, 2 guide tubes, negative control) pass.

## Regenerating PNGs (pinned OpenSCAD docker image)

```bash
IMG="openscad/openscad@sha256:147e48525bec392bcf628d7a6d5ea4ccac71b16251952328f86e1061cbf47c37"
REPO="$(git rev-parse --show-toplevel)"
run_scad() {
  docker run --rm --init --user "$(id -u):$(id -g)" -e HOME=/tmp \
    -v "${REPO}:/w" -w /w/hardware/TreddyI/enclosure "$IMG" \
    xvfb-run -a -s "-screen 0 1400x900x24" openscad "$@"
}
run_scad --render -D 'part="none"' -D 'mode="closed"' --imgsize=1400,900 --camera=45.0,9.1,8.55,55,0,35,185 -o treddy_enclosure_top.png treddy_render.scad
run_scad --render -D 'part="none"' -D 'mode="closed"' --imgsize=1400,900 --camera=45.0,9.1,8.55,235,0,0,185 -o treddy_enclosure_bottom.png treddy_render.scad
run_scad -D 'part="none"' -D 'mode="open"' -D 'show_lid=true' --imgsize=1400,900 --camera=45.0,9.1,16.0,55,0,35,205 -o treddy_enclosure_open.png treddy_render.scad
run_scad -D 'part="none"' -D 'mode="section"' --imgsize=1400,900 --projection=o --camera=22.0,11.25,8.5,90,0,0,85 -o treddy_enclosure_section.png treddy_render.scad
```

## Assumptions / not validated

* **Part heights are estimates**: jacks `12.5` (datasheet), `K1` `5.2`, `U1 + W.FL plug + cable bend` `4.0` (the budget), `J3` `3.26`, `L1` `2.0`, `C1/C6` `1.8`, switches `1.6`, every other `F.Cu` part `1.2`, `B.Cu` test pads `0.2`. Measure the built board.
* **W.FL**: position is the footprint marker; plug height, exit direction (`-Y`), and bend radius are assumed.
* Switch plunger travel is not modelled (`0.5 mm` tube gap assumes B3U travel < `0.5 mm`).
* **RF**: antenna is `0.2 mm` from the board edge; no detuning check. RSSI survey needed.
* Snap strength, `0.50 mm` lap-half flex, `0.40 mm` pigtail groove backing, and `usb_lid_tab()` fit are untested on a physical print.
