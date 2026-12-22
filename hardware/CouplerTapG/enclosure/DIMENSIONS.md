# Treddy (CouplerTap Rev G) enclosure

Source: `treddy_case.scad` (board coordinates; origin = board outline corner, +Y
toward the USB-C edge, Z = 0 at the outside of the floor). Parts: `treddy_base.stl`
(as modelled, floor down) and `treddy_lid.stl` (already flipped, ceiling down,
ready to slice). Regenerate and check with
`/usr/bin/python3 validate_enclosure.py [--board PATH] [--write-stl]`. It reads
`../kicad/Treddy.kicad_pcb` through `pcbnew` (override with `--board`), renders
with the same pinned OpenSCAD docker image as Rev F, and prints one PASS/FAIL line
per probe (exit status 1 on any FAIL). `treddy_render.scad` + `mj56881.stl` are
picture-only (the PNGs); the printable parts need neither.

**Status: modelled fit only.** Nothing here has been printed or fitted to a real
board. Heights of parts are datasheet-class estimates (see Assumptions).

## Result

| Item | Value |
|---|---|
| Outer | **61.40 x 19.60 x 21.60 mm** (target 61.9 x 20.0 x 21.6) |
| Cavity | 58.4 x 16.6 mm; 4.3 under the board, 12.7 above it |
| Walls / floor / ceiling | 1.5 mm |
| Base / lid height | 11.5 / 14.1 mm as printed (split 4.1 mm above the board top) |
| Print clearance | 0.2 mm everywhere (lap, jacks, USB-C, X and Y) |
| Closure | lap joint + 4 snap bumps (2 per long wall). No screws, no hardware |
| Material | PETG or ABS; the bumps need ~0.3 mm of wall flex, PLA will crack. No metal or conductive filament (antenna inside) |

X and Y come out under the target: the MJ56881 mouths sit 0.13 mm *inside* the
short edges (Rev F's jacks overhung), and the J3 shell front is flush with the
Y=16.2 edge. Height is the target: 1.5 + 4.3 + 1.6 + 12.7 + 1.5, where 12.7 =
12.5 mm jack + 0.2 mm.

## Board data used (from the .kicad_pcb)

| Item | Value |
|---|---|
| Outline | 58.0 x 16.2 mm, 1.6 mm (stackup 1.59) |
| J1 (CONSOLE) / J2 (MOTOR) | MJ56881 mouth 0.13 mm inside X=0 / X=58, centre Y=8.1; body 12.95 deep x 15.2 wide x 12.5 high |
| J3 USB-C | bottom face, centre X=24.0, shell front Y=16.2 (flush), shell 8.94 x 7.35 x 3.26 |
| LED1 / LED2 | (41.6, 1.0) / (41.6, 3.0), face up |
| SW1 RST / SW2 BOOT | bottom face, plunger centres (21.9, 2.0) / (27.0, 2.0); 1.6 mm high |
| U1 | bottom face, body X 0.05..15.45, Y 0.4..15.8; W.FL marker at (12.25, 2.0) |
| Mounting holes | none |

## Openings

| Opening | Size | Notes |
|---|---|---|
| RJ45, both ends | 12.8 wide x 11.0 high (1.4..12.4 above the board top), centred Y=8.1 | the jack STL mouth is 12.4 wide x 7.4 high (1.9..9.3) with a latch slot to 12.1. Mouth is 0.33 mm behind the inner wall face, 1.83 behind the outer. Probes: an 11.7 mm plug + latch envelope and the exact STL aperture both clear |
| USB-C, Y=16.2 wall | 12.8 wide x 7.0 high, X 17.6..30.4, Z 0.67..7.67 (base only) | centred on the plug axis, 1.63 below the board bottom face (half the 3.26 shell), passes a 12.35 x 6.5 overmold; top stays below the lid skirt (7.65). 0.67 mm of wall remains under it |
| Button holes, floor | 2.4 mm dia at (21.9, 2.0) and (27.0, 2.0) | see Button access |
| LEDs | one merged block (two 3.0 mm OD tubes, 2.0 mm apart) with two 1.5 mm bores, from 1.2 mm above the board to the top face | 0.5 mm web between bores; print natural or white for a diffuse pipe |
| Vents | none | |

## Button access

* Hole 2.4 mm through the 1.5 mm floor, continued by a guide tube (3.8 mm OD,
  2.4 mm bore, 0.7 mm wall) rising to **z = 3.7**, which is **2.2 mm above the
  floor** and **0.5 mm short of the switch** (plunger tip z = 5.8 - 1.6 = 4.2).
* **Plunger recess below the outer floor surface: 4.2 mm** (hole length 3.7 mm
  of bore plus the 0.5 mm gap). A 2.0 mm pen tip or paperclip fits the 2.4 mm bore
  with 0.2 mm radial play and reaches the plunger; a fingertip cannot.
* The board cannot be pushed onto the switch plunger: the tube ring (2.4..3.8)
  meets the switch body, not the 1.5 mm plunger, after 0.5 mm of travel.
* Labels "RST" (left of its hole) and "BOOT" (right of its hole), Quicksand Bold
  2.0 mm, engraved 0.4 mm into the OUTSIDE floor face, mirrored in Y so they read
  correctly looking at the bottom with X to the right (see
  `treddy_enclosure_bottom.png`). The floor prints on the bed, so they are the
  first layers: check legibility on a first print.
* Probes: a 2.0 mm rod from outside to the plunger tip passes without touching
  plastic (so each hole axis is within 0.2 mm of the switch centre), the tube is
  present, and the tube hits no bottom part (switches included).

## Board retention

The board has no holes, so it is captured by its edges (spans are checked against
the board's own footprint boxes, 0.15 mm margin, and by CSG against the part
envelopes):

* **Ledges** (base, under the board, 0.7 mm overlap, top at the board underside):
  Y=0 edge X 16.3..18.9, 36.0..41.6, 51.2..57.4; Y=16.2 edge X 36.5..49.5;
  X=58 edge Y 11.0..15.5. The X=0 end has none: U1 covers it, and the module's
  underside is 0.3 mm over the floor, so it is the vertical stop there.
* **Feet** (lid, 0.1 mm above the board top, 45 degree gusset, no supports):
  Y=0 edge X 36.3..37.8; Y=16.2 edge X 15.7..17.6, 26.5..35.6, 41.3..42.4 (the
  only top-side spans free of parts; the jacks occupy both ends).
* Ceiling 0.2 mm above the jack tops is a backstop against lift.

## Antenna

FPC pocket on the **inside of the Y=0 long wall**, X 3.0..38.0, Z 12.6..18.6
(5.2..11.2 above the board), 0.4 mm deep into the lid wall: fits a **35 x 6 mm**
FPC antenna, clear of the light-pipe block (X 40.1..43.1).

Pigtail: the W.FL connector is at (12.25, 2.0), under the module. The cable
leaves toward -Y at z = 2.6 (middle of the 4.0 mm budget), crosses the board edge
below the board, and climbs a 2.0 mm groove at X = 12.25 (1.1 mm deep in the base
and lid wall, 0.3 mm in the lap tongue, notch through the lid skirt) to the
antenna. A 1.13 mm cable fits it clear of the board edge (probe).

## Labels

Lid top, engraved 0.4 mm, Quicksand Bold from the app's font file
(`../../../kotlin/app/src/main/res/font/quicksand_bold.ttf`, relative to the
scad): "Treddy" (size 5.0, X=28), "CONSOLE" (X=7, over J1) and "MOTOR" (X=51,
over J2), size 2.4. The validator fails on any OpenSCAD warning, so a missing font
file fails the render; a text-only render with and without the font file differs
(9968 vs 4924 byte SVG), and the renders show Quicksand's rounded terminals.

## Validated (by `validate_enclosure.py`, all pass on `kicad/Treddy.kicad_pcb`)

* SCAD board numbers equal the PCB (outline, jack Y and mouth inset, J3 X and
  shell front, LED and switch centres, W.FL position).
* Base and lid render clean (closed manifold, positive volume, no warnings), outer
  size as above.
* CSG intersection empty for: every top and bottom footprint box at the heights
  below, the PCB, both plug envelopes and jack apertures, the USB overmold, both
  LED beams, both button tools, the antenna, the pigtail, and base vs lid. Ledges,
  feet, tubes and light pipes are present where expected. Wall, floor and ceiling
  measure 1.50 mm. A deliberate overlap is detected (control).

## Assumptions / not validated

* **Part heights are estimates**: jacks 12.5 (datasheet), K1 5.2, J3 3.26, U1 +
  W.FL plug + cable bend 4.0 (the budget), L1 2.0, C1/C6 1.8, switches 1.6, every
  other top part 1.2, every other bottom part 1.2 (from the brief; a 0805 or 1206
  part above that would break the 0.3 mm margin). Measure the built board.
* **W.FL**: position is the footprint marker; the plug height, the cable exit
  direction (assumed toward -Y) and the bend radius are assumed. The antenna feed
  end must reach X = 12.25 in the groove (slack folds in the pocket).
* The switch plunger travel is not modelled; the 0.5 mm tube gap assumes the
  B3U's travel is under 0.5 mm.
* **RF**: the antenna is 0.2 mm from the board edge beside the plastic jack
  bodies; no keep-out or detuning check. RSSI survey needed.
* Snap strength and lap fit untested (bump 0.5 mm into a 0.65 mm tongue).
* No printed plug/latch check; 12.8 x 11.0 is sized from the jack's mouth STL.
* The USB opening leaves 0.67 mm of wall below it; thin, check it on the first print.
* Board file used for the final run: the 13:24 `kicad/Treddy.kicad_pcb`; routing
  may still change, so re-run the script after any placement change.
