# CouplerTap Rev F enclosure

Source: `couplertap_case.scad` (board coordinates; origin = board outline corner).
Parts: `couplertap_base.stl` (as modelled, floor down) and `couplertap_lid.stl`
(already flipped, ceiling down, ready to slice). Regenerate and check with
`/usr/bin/python3 validate_enclosure.py [--write-stl]`. It reads the live
`kicad/CouplerTap.kicad_pcb` through `pcbnew`, renders with the same pinned
OpenSCAD docker image as Rev E, and runs the probes listed below.

**Status: modelled fit only.** Nothing here has been printed or fitted to a
real board. Heights of parts are estimates (see Assumptions).

## Result

| Item | Value |
|---|---|
| Outer | **41.94 x 28.87 x 22.50 mm** (target 41.4 x 28.8 x 22.5) |
| Cavity | 38.94 x 25.87 mm; 4.3 under the board, 13.6 above it |
| Walls / floor / ceiling | 1.5 mm |
| Base / lid height | 11.5 / 11.0 mm (split 4 mm above the board plane) |
| Print clearance | 0.2 mm everywhere (lap, jacks, USB-C, X and Y) |
| Closure | lap joint + 4 snap bumps (2 per long wall). No screws, no hardware |
| Material | PETG or ABS; the bumps need ~0.3 mm of wall flex, PLA will crack. No metal or conductive filament (antenna inside) |

X is 0.54 mm over the target and Y 0.07: the 1.5 mm walls leave no slack in
the 38.4 mm board, the jack mouths overhang each end by 0.07 mm, and the
0.2 mm print clearance is on both sides. Y is set by the USB-C shell, which
sticks out 0.47 mm past the Y=25 edge.

## Board data used (from the .kicad_pcb)

| Item | Value |
|---|---|
| Outline | 38.4 x 25.0 mm, 1.6 mm |
| J1 (CONSOLE) | mouth off X=0, centre Y=7.92, overhang 0.07 mm |
| J2 (MOTOR) | mouth off X=38.4, centre Y=7.92, overhang 0.07 mm |
| J3 USB-C | centre X=5.66, mouth on the **Y=25 edge**, shell front at Y=25.47 |
| LED1 / LED2 | (27.60, 24.00) / (31.60, 24.00), face up |
| U1 | bottom, X 0.05..15.45, Y 0.2..15.6 (module body) |
| Mounting holes | none on the board (no NPTH, no screw copper) |

CONSOLE = J1 = X=0 end, MOTOR = J2 = X=38.4 end (README and the board's
silkscreen text positions). Both words are engraved 0.4 mm deep on the lid.

## Openings

| Opening | Size | Notes |
|---|---|---|
| RJ45, both ends | 12.8 wide x 14.0 high, through the 1.5 mm wall | plug 11.7 + latch; jack mouth is 0.2 mm behind the wall, boots stay outside. Probe: 11.7 x 12.8 plug envelope clears both |
| USB-C, Y=25 wall | 12.8 wide x 6.6 high, centred on J3 | passes a 12.35 x 6.5 overmold centred 1.6 mm above the board. Reaches X=-0.69 into the rounded corner, 1.08 mm of corner wall left |
| LEDs | 3.0 mm OD / 1.5 mm bore tubes from the lid ceiling to 1.2 mm above the board, bore open through the top | print in natural or white filament for a diffuse pipe, or fit a 1.5 mm rod |
| Vents | none | dissipation is a TPS54202 buck at light load; add slots in the lid over the jacks if the bench shows heat |
| TP14/TP15 (EN, IO0) | no access holes | USB-JTAG auto-reset covers normal flashing; open the lid for tweezers |

## Board retention

The board has no holes, so it is captured by its edges:

* **Ledges** (base, under the board, 0.7 mm overlap, top at the board underside):
  Y=25 edge X 12.6..22.0, Y=0 edge X 16.0..23.0, X=38.4 edge Y 11..19,
  X=0 edge Y 16..25. These are the only edge spans free of bottom parts.
* **Feet** (lid, 0.1 mm above the board top, 45 degree gusset so no supports):
  Y=25 edge X 33.2..38.0 and X=38.4 edge Y 16.4..24.4 (the only top-side
  spans free of parts; the jacks occupy the rest of the top edges).
* The ceiling sits 0.2 mm above the jack tops, a backstop against lift.

The probes check these touch the board faces and hit no component.

## FPC antenna

Pocket on the **inside of the Y=0 long wall**, X 3.0..38.0, Z 12.6..18.6
(5.2..11.2 mm above the board), 0.4 mm deep into the lid wall. Fits a
**35 x 6 mm** FPC antenna. A 40 x 10 does not fit: the wall is 38.9 mm long
and only 8.5 mm of lid wall is above the lap joint. It is the wall farthest
from the plugs' cable axes (the cables leave at the X ends, jack axes at
Y=7.9, 8 mm away).

Pigtail: a 2.0 mm wide groove at X=3.0 runs from 1 mm above the floor to the
antenna, 1.1 mm deep in the base and lid wall (0.4 mm of wall left), 0.3 mm
in the lap tongue, and a notch through the lid skirt. A 1.13 mm cable sits in
it clear of the board edge (probe).

## Validated (by `validate_enclosure.py`, all pass)

* SCAD board numbers equal the PCB (outline, J1/J2 Y and overhang, J3 X and
  mouth, LED centres).
* Base and lid render clean (closed manifold, positive volume), outer size as
  above, assembled height 22.50.
* CSG intersection is empty for: every top and bottom footprint box at the
  heights below, the PCB itself, both plug envelopes, the USB overmold, both
  LED beams, the antenna, the pigtail, and base vs lid. Ledges and feet touch
  the board faces. A deliberate overlap is detected (control).

## Not validated / open

* **Part heights are estimates**, not 3D-model data: jacks 13.4, K1 5.6, J3
  3.3, other top parts 1.0, U1 4.0 (module 2.4 + connector, the task's
  figure), other bottom parts 2.5. Measure the built board.
* **U.FL/W.FL position on U1 is unknown**, so the pigtail path under the
  module is not modelled; the groove assumes it reaches the Y=0 edge near
  X=3. The connector is MHF III, so the pigtail and antenna cable must match.
* **RF:** the antenna is 0.2 mm from the board edge and its GND, beside the
  plastic jack bodies. No keep-out or detuning check. An RSSI survey is
  needed; if poor, move the pocket (it is a lid-only change).
* Snap strength and lap fit are untested; the bump engages 0.3 mm into a
  0.65 mm tongue. First print: check the lid seats and opens without
  cracking; adjust `bump`, `gap`.
* No printed plug/latch check: 12.8 x 14.0 is sized to the standard plug, not
  tried with the real patch cables or the treadmill harness.
* Ledge/foot spans were taken from footprint bounding boxes plus 0.2 mm; re-run
  the script after any placement change.
