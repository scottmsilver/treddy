# Treddy (CouplerTap Rev G)

**Status: HOLD, inherited from Esp32Tap Rev E and CouplerTap Rev F.** Do not
submit fabrication, authorize substitutions, pay, or connect an Emulate-capable
build to a treadmill until Rev E's vendor, firmware, harness and bench gates are
closed and the open items below are re-run. Nothing here was ordered, quoted or
added to a cart.

Treddy is Rev F's circuit and safety topology on an **in-line** board: one RJ45
jack wide, J1 (CONSOLE) opening off one short edge, J2 (MOTOR) off the other,
the relay between them. The directory is `hardware/CouplerTapG/`; the board,
its files and its silkscreen are named Treddy. Rev E's `tools/design.py` stays
the electrical source of truth, Rev F's shrinks it, and `tools/design.py` here
imports Rev F's and lists only Rev G's changes.

## Where it stands

**The board is not fab-ready.** The board in `kicad/` is 61.0 x 16.2 mm: every
signal is routed and DRC reports zero violations at every severity, but one
GND connection is still open (R24 pad 2, the RELAY_GATE pull-down's ground,
sits in a pocket of F.Cu pour that no via or track reaches).
`tools/export_fab.py` refuses a board with unconnected items, so **`fab/`
holds no Gerbers, BOM or CPL**, and the two renders there are of the earlier
58 mm attempt. The search was stopped by the owner's deadline, not finished.

Not run on this board: fab export, the byte-for-byte rebuild test, the panel,
any JLC quote or placement preview (the existing quote tool leaves a project
draft in the account on every run, so it was not started), the enclosure
validator and renders at 61 mm (`enclosure/sync_scad.py` has written the
61 mm constants into the .scad; the STLs and PNGs are still the 58 mm ones).

### Length search

Freerouting gives the same route for the same input, so each row is one
deterministic outcome; small input changes give a different one.

| Length | Configuration | Outcome |
|---|---|---|
| 49.9 mm | the study's floor plan | not built (no switches, no label room, parts the power review rejected) |
| 54.0 | a via at every GND pad first | 24 to 30 connections unrouted |
| 58.0 | a via at every GND pad first | 14 to 21 unrouted |
| 58.0 | GND pads tied in after routing | all signals routed; 14 to 19 GND connections open |
| 58.0 | as above, J3's GND pre-routed | 6 to 8 unrouted after four strategies |
| 59.0 / 60.0 | middle stretched evenly | routed; one or more vias left against a pad that cannot be moved, repair rounds did not converge |
| 61.0 | a part-free band opened east of U1 on the bottom only | routed, 0 violations, 9 GND connections open |
| 61.0 | band on both faces, 11 GND pads given a via first | **routed, 0 violations, 1 GND connection open (the board in `kicad/`)** |
| 61.0 | same, R24's GND pad also given a via first | a via left against a pad; the repair round then left 3 to 17 unrouted |
| 62.0 | band on both faces | routed, 0 violations, 1 GND connection open (R29); with R29 tied, 4 open |
| 60 to 65 | a via at every GND pad first (band layout) | 8 to 14 unrouted: the blind GND stubs wall in U2 pin 3, J3's D+/D- pads and U1's pins |
| 61 to 63 | via keep-outs round every pad given to the router | 4 to 23 unrouted |

More length alone does not finish it. Two things remain, both local:
Freerouting stands vias flush against a pad of their own net where a part is
boxed in, and the generator cannot always move them to the 0.15 mm mask dam
afterwards; and a GND pad that the tracks box in on its own layer has no way
to the plane once routing is done. Each fix to one changes the router's input
and so the whole route. The likely way through is hand-placed GND vias and
stubs for the pull-down resistors and ICs along the top edge and in the USB
strip (as `add_usb_ground` does for J3), so that neither is left to chance.

## What changed from Rev F

| Item | Rev F | Rev G | Why |
|---|---|---|---|
| Shape | 38.4 x 25.0 mm, jacks back to back | 61.0 x 16.2 mm, jacks in line | thinner box; the board is as wide as one jack |
| J1, J2 | Molex 44144-0003 (C585890) | HanRun/Heling MJ56881-B011 (C501473) | 12.5 mm high, all-plastic, two 1.2 mm pegs |
| J3 | HRO TYPE-C-31-M-12, top, plated shell tabs | Hroparts TYPE-C-31-M-22 (C530612), **bottom**, all SMD | no plated holes through the board under K1; GCT USB4110-GF-A (C5143397) is a drop-in |
| SW1 / SW2 | test pads TP14 / TP15 | Omron B3U-1000P (C231329) on the bottom, on Rev E's nets | real reset and boot buttons, pressed through the floor |
| U2, L1 | TPS54202, 10 uH | TPS62933DRLR (C3200405) at 1.2 MHz, 2.2 uH FTC303020D2R2MBCA (C7423318) | see Power |
| R1 / R2 | 100k / 22k | 47k / 15k | 0.800 V reference: 3.307 V |
| C24 | none | 33 nF soft-start cap | TPS62933 SS pin must not float |
| R3, R14, C3, C7, C12 | fitted | removed | see Power |
| Silkscreen | none | Quicksand Bold labels on both faces | see Labels |
| Inner copper | 0.5 oz | **1 oz** (a JLC order option) | the +8 V band between the jacks, see Pass-through |

Everything else is Rev F's part for part: U1 MINI-1U and its pin map, the
TPS3700 window supervisor, the AND gates, the TPS70950 relay supply gated by
RELAY_GATE, the liveness pump, the bus ESD, F1, D1 and D3.
`tests/test_design.py` holds Rev G to Rev E net by net apart from the changes
in the table, and pins the safety parts and nets to Rev F's.

Pin 6 is cut through K1 (console pin 6 to K1 NC_A, motor pin 6 to COM_A: the
unpowered relay bypasses). Pins 1, 2, 3, 4, 5, 7 and 8 pass straight through.
The jacks face opposite ways, so every pass-through net crosses the board's
centre line on its way.

## Footprints

`tools/gen_footprints.py` writes three project footprints under `kicad/`, each
from a source pinned by digest:

- `RJ45_SMD.pretty/RJ45-SMD_MJ56881-B011`: the study's conversion of LCSC's
  EasyEDA data, rewritten as a current KiCad footprint with the two peg holes
  unplated. Checked against Heling's drawing MJ56881-XX11-HXRN1-X rev A02 (the
  LCSC datasheet for C501473): 8 pads 0.70 x 3.28 mm at 1.02 mm pitch, tabs
  2.94 x 5.00 mm 9.70 mm apart, pegs 1.20 mm 11.20 mm apart. The drawing rates
  the contacts at **1.5 A**.
- `Connector_USB.pretty/USB_C_Receptacle_HRO_TYPE-C-31-M-22`: KiCad 10.0.5's
  GCT USB4110 land pattern. Against the Hroparts drawing the signal pads and
  the two 0.65 mm pegs agree; the drawing is too coarse to read the shell pad
  size to better than about 0.2 mm (KiCad: 2.18 x 2.0 mm, 10.22 mm apart;
  drawing: 10.14 mm apart). The four GND end pads are 0.05 mm shorter at the
  peg holes so the board's 0.20 mm copper-to-hole rule holds; both vendors'
  patterns leave 0.175 mm there.
- `RF_Module.pretty/ESP32-S3-MINI-1U`: Rev F's.

SW1/SW2 use KiCad's `Button_Switch_SMD:SW_SPST_B3U-1000P` unchanged (two
0.9 x 1.7 mm pads 3.4 mm apart). It was not re-checked against Omron's
drawing here.

## Board

`kicad/Treddy.kicad_pcb` is generated by `tools/gen_pcb.py` from
`tools/design.py` and `tools/layout.py`.

- **F.Cu**: J1 and J2 at the ends, K1 between them, bus ESD and tap resistors
  beside J1's pins, the gates (U6, U7), the liveness pump and Q3 beside K1,
  the relay driver, LEDs, U5 and its caps toward J2.
- **In1.Cu**: solid GND. **In2.Cu**: +3V3, with a +8V_RAW band 6.4 mm wide
  down the middle from J1's pins to J2's. No tracks on either.
- **B.Cu**: U1 under J1, J3 with its mouth on the Y = 16.2 edge, SW1/SW2 and
  the USB parts beside it, test pads, and the supervisor and buck under J2.
- Rules are Rev F's (track/space 0.15/0.10 mm signals, 0.15 mm power, vias
  0.5/0.3 and 0.6/0.3 mm, 0.3 mm copper to edge, the 0.15 mm via-to-pad mask
  dam with DRC enforcing the 0.10 mm floor) with these differences, each
  stated in `tools/layout.py`:
  - **VIN is 0.30 mm wide, not 0.40.** The TPS62933's SOT-583 pins are
    0.30 mm wide at 0.50 mm pitch; a 0.40 mm track cannot reach pin 3 and keep
    0.15 mm from pins 2 and 4.
  - **`npth_inside_courtyard` is switched off.** J1's pegs sit over U1 and
    J3's under K1, on the far face in both cases. KiCad cannot tell that from a
    collision, so `tests/test_pcb.py` lists the allowed pairs and checks every
    peg hole against all pad copper instead (0.25 mm minimum; J1's pegs clear
    U1's lands by 0.40 mm with U1 not moved).
  - **`text_thickness` is switched off.** KiCad's stroke-weight test for
    TrueType text does not track stroke width (it flags Quicksand Bold's T and
    H at 2.0 mm, where the stems are 0.35 mm). The test measures the plotted
    glyphs instead.
  - The silkscreen checks Rev F had nothing to run on (`silk_overlap`,
    `silk_over_copper`, `silk_edge_clearance`, `text_height`) are on.
  - The router is asked for 0.01 mm more clearance than DRC checks: at
    exactly 0.10 mm Freerouting left one track 0.096 mm from a pad.
- **GND pads are tied in after routing.** With a via beside every GND pad, as
  Rev F does, Freerouting left 14 to 21 connections unrouted on this board.
  The generator fans out +3V3, +8V_RAW and the GND pads of the bulk caps, K1,
  U5 and U1's thermal pad first, routes the signals, then gives each remaining
  GND pad a via where one still fits; the rest reach the outer GND pours
  (0.12 mm clearance and neck, against Rev F's 0.20), and a pad DRC still
  finds isolated gets a track to a GND via on its own layer where a path
  exists. On the current board that does not reach every pad.
- The router result is pinned in `kicad/Treddy.routes.json`; a rebuild from it
  takes several minutes. The byte-for-byte rebuild test was not run.

### Length

The width is the jack's (16.2 mm). The length search is in the results above.
The study's 49.9 mm floor plan packs courtyards to 55 % and does not route; it
also has no switches, no label room, an 0805 fuse, a SOD-323 D1 and a 2520
inductor, which Rev G's power review did not keep.

## Pass-through (2 A)

Each +8 V and GND jack pin has one 0.7/0.4 mm via fed by a pad-wide (0.70 mm)
F.Cu stub: at the inner end of J1's pads (under the jack and under U1's body,
where the module has no lands) and at the outer end of J2's. GND returns on
the In1 plane. +8 V runs about 31 mm on the In2 band. `tools/pass_through.py`
(IPC-2221B) reads the routed board: the band is 6.4 mm wide but the signal vias
that cross it leave about 3 mm at the worst X. In JLC's default 0.5 oz inner
copper that section computes to about +20 C at 2 A, over the 10 C limit, so
**Rev G orders 1 oz inner copper**, where it is about +5 C. The MJ56881's
1.5 A contact rating makes one contact carrying the whole 2 A (Rev E's
unsupported `RJ45_SINGLE_OPEN_2A` case) a jack overload as well as a copper
question.

## Power

`tools/sim_buck.py` derives every value from the TPS62933 datasheet
(SLUSEA4D) and prints a pass/fail line for each; `tools/sim_hotplug.py` re-runs
Rev E's hot-plug deck with Rev G's capacitance and the SMF10A.

- **1.2 MHz, 2.2 uH.** RT is tied to GND. Table 10-2's row for 3.3 V at
  1200 kHz: 2.2 uH, 30 uF typical and 10 uF minimum effective COUT.
- **L1 is 3 x 3 mm, not 2520.** The TPS62933's high-side limit is 4.2 / 5.0 /
  5.8 A. The study's SWPA252012S and the 2520 molded parts in JLC stock
  saturate at 2.3 to 3.8 A; the FTC303020D2R2MBCA is listed at 6 A.
  A TPS62932 (2 A, 3.4 A typical limit) with a 2520 part is the smaller
  alternative and was not taken, to keep the part the brief names.
- **F1 and D1 stay Rev F's** (1206 0.75 A PTC, 3 A SOD-123F Schottky). An 0805
  0.5 A / 16 V PTC is up to 0.85 ohm after a trip against 0.29 ohm, which
  costs the supervisor's undervoltage headroom, and a 1 A SOD-323 diode cannot
  carry what a PTC passes just below its trip current.
- **C6 alone** (47 uF/10 V X5R 1206) is 27 uF nominal and 21.6 uF worst at
  3.3 V bias: over the datasheet minimum, under its typical figure unless C8
  at the module is counted (33.6 uF). C7 is removed.
- **C3 removed**: C1 22 uF + C2 10 uF + C4 100 nF at the pin; the datasheet
  asks for 10 uF + 0.1 uF.
- **R3/R14 removed, EN floats.** In Rev E the divider only kept the TPS54202's
  EN under its absolute maximum; its start threshold (about 3.7 V) was below
  that part's own UVLO. The TPS62933's EN has an internal pull-up and a 6 V
  absolute maximum, and the same divider would sit at its 5.5 V recommended
  limit at the 17 V clamp. The internal UVLO starts the buck at 3.4 to 3.8 V.
  Neither the divider nor the buck's UVLO is a safety gate: the TPS3700 window
  (6.4 to 10.6 V on VIN) drives TREAD_OK, which gates the relay supply and the
  transmit buffer in hardware whether or not the MCU runs. A floating EN is a
  0.7 uA node, so board leakage can only turn the buck off, which drops the
  relay into bypass.
- **C12 removed**: the datasheet asks for a feed-forward cap when R1 is over
  100 k; R1 is 47 k.
- **C24 33 nF**: soft start 4.8 ms typical (4.1 to 5.9 ms), as the TPS54202's
  fixed 5 ms.
- D3 (SMF10A, 200 W) against the supervisor window: its breakdown is 11.1 V
  minimum, above the 10.6 V overvoltage trip, so the supervisor withdraws
  permission before the TVS conducts.

Results (`tests/test_power.py`, 25 tests pass): VIN capacitance 13.3 uF nominal
/ 12.0 uF worst effective (Rev E's deck: 26 / 22), COUT 27.0 / 21.6 uF; every
one of Rev E's `buck_averaged` bands holds with only the four capacitances
changed. Hot-plug with the SMF10A and Rev G's capacitance: every Rev E band
holds; worst peak VIN 12.9 V (13.1 V with no TVS), worst D3 current 2.2 A
against its 11.8 A rating, worst D3 energy 0.3 mJ. Three recommendations are
missed and printed as warnings, not limits: nominal COUT is 27 uF against the
datasheet's typical 30 uF unless C8 is counted, and the worst-case output
over the full temperature range is 3.19 to 3.42 V (inside the module's 3.0
to 3.6 V). Rev E's non-claims stand: an averaged model, no switching loop, no
saturation, no vendor model.

## Labels

Silkscreen is in **Quicksand Bold**, the app's typeface
(`kotlin/app/src/main/res/font/quicksand_bold.ttf`), not KiCad's stroke font.
`gen_pcb.py` points fontconfig at that directory only and embeds the font file
in the board, so every later `kicad-cli` run draws the same outlines with
nothing installed; the Gerbers carry filled outlines. At the label size
(1.05 mm) the capitals are 1.03 mm high and the stems 0.18 mm, against JLC's
1.0 mm and 0.15 mm (capability page read 2026-11-29; pad to silkscreen
0.15 mm). The wordmark is 1.7 mm.

- Top: `Treddy`, `Rev G`, `CONSOLE` beside J1's pins, `MOTOR` beside J2's,
  `STA` (LED1, status, green) and `PWR` (LED2, +3V3, red), and the two test
  pads on that face.
- Bottom: `RST` beside SW1, `BOOT` beside SW2, `USB` beside J3, and the test
  pads.
- A dot marks pad 1 (pin 1; the cathode of D1, D3 and the LEDs) where one fits.
- Each label goes in a free spot beside its part: clear of pads, holes, mask
  openings, every courtyard and the edge. The tests check each label is next
  to what it names and nearer to it than to its neighbour.
- There are no reference designators: the board has no room for them.

The board has no room for full net names at the test pads, so each carries a
short form:

| Pad | Label | Net | Face |
|---|---|---|---|
| TP1 | TX0 | U0TXD | bottom |
| TP2 | RX0 | U0RXD | bottom |
| TP3 | 3V3 | +3V3 | bottom |
| TP4 | GND | GND | bottom |
| TP5 | VIN | VIN (protected) | bottom |
| TP6 | 5V | +5V_RLY | top |
| TP7 | TOK | TREAD_OK | bottom |
| TP8 | RGT | RELAY_GATE | bottom |
| TP9 | RSW | RELAY_SW | bottom |
| TP10 | TXG | TX_GATE | bottom |
| TP11 | TXD | TX_DRV | bottom |
| TP12 | NC | K1_NC_FB | bottom |
| TP13 | NO | K1_NO_FB | bottom |

## Buttons

SW1 (reset) and SW2 (boot) are Omron B3U-1000P: 3.0 x 2.5 mm, 1.6 mm high,
top-actuated, 39 405 in JLC stock on the snapshot date. They sit on the bottom
face, so their plungers face the enclosure floor, and each is pressed with a
pen tip or a paperclip through a hole in the floor (`enclosure/DIMENSIONS.md`
has the hole, guide tube and recess numbers). They add no length: they share
the strip between U1 and J3 with the USB parts.

## JLC placement (CPL)

`tools/export_fab.py` is Rev F's exporter. Rev E's and Rev F's
preview-measured rotation corrections carry over for unchanged parts. **No
Rev G part has been on a JLC preview.** For the new parts the correction is
derived from LCSC's own EasyEDA footprint of each part (JLC places its model
in that frame); `design.LCSC_FOOTPRINT_PAD1` records pad 1 there and
`tests/test_pcb.py` derives the angle to pad 1 of the KiCad footprint:

| Part | LCSC | KiCad footprint vs LCSC's | Correction |
|---|---|---|---|
| J1, J2 MJ56881 | C501473 | the same drawing (the footprint is made from it) | 0, no centroid offset |
| J3 TYPE-C-31-M-22 | C530612 | same way round, mouth toward +Y, A1 at -X | 0; centroid (0, -1.215) mm, the pad-box centre, as Rev F measured for its USB-C part |
| U2 TPS62933DRLR | C3200405 | LCSC draws pin 1 at (+0.64, +0.75), KiCad at (-0.74, -0.75) | **180** |
| L1 FTC303020D | C7423318 | same; two pads | 0 |
| SW1, SW2 B3U-1000P | C231329 | same (pads at +-1.7 mm, 0.8 x 1.7 against KiCad's 0.9 x 1.7); two pads | 0 |

These are derivations, not readings: every orientable part that is new or has
changed face is on `design.JLC_PREVIEW_PENDING`, which `export_fab.py`
prints, and a preview capture is required before any order.
`tools/jlc_preview_check.py` and its tests are ported and pass on synthetic
captures.

## 3D models

`kicad/3d/MJ56881-B011.step` is LCSC's STEP of the jack, used for the renders
only. KiCad's library has no model for the USB4110 pattern or the
ESP32-S3-MINI-1U, so J3 and U1 render as bare pads.

## Regenerate

```bash
python3 hardware/CouplerTapG/tools/design.py                # validate
python3 hardware/CouplerTapG/tools/gen_footprints.py        # kicad/*.pretty (--check to verify)
python3 hardware/CouplerTapG/tools/jlc_snapshot.py          # bom/JLC-STOCK-SNAPSHOT.json (network, read-only)
/usr/bin/python3 hardware/CouplerTapG/tools/gen_pcb.py      # kicad/Treddy.kicad_pcb from the pinned route
/usr/bin/python3 hardware/CouplerTapG/tools/gen_pcb.py --reroute   # run the autorouter again (10 to 30 min)
python3 hardware/CouplerTapG/tools/export_fab.py            # fab/ (--check to verify)
python3 hardware/CouplerTapG/tools/sim_buck.py              # TPS62933 design numbers + Rev E buck deck (ngspice)
python3 hardware/CouplerTapG/tools/sim_hotplug.py           # Rev E hot-plug deck with Rev G parts (ngspice)
python3 hardware/CouplerTapG/tools/pass_through.py          # 2 A pass-through temperature rise
/usr/bin/python3 hardware/CouplerTapG/enclosure/validate_enclosure.py [--write-stl]
python3 -m pytest -q hardware/CouplerTapG/tests             # needs kicad-cli, ngspice and /usr/bin/python3 with pcbnew
```

## Open

- **GND is not fully connected** (above). Until it is, there is no fab package.
- No part new in Rev G has been on a JLC placement preview; no quote was taken.
- 1 oz inner copper is an order option whose price was not quoted.
- The B3U-1000P footprint is KiCad's, not re-checked against Omron's drawing.
  The USB-C shell pads were checked only as far as the Hroparts drawing's
  resolution allows.
- The `STA` label stands between LED1 and LED2, as near one as the other
  (`tests/test_pcb.py::test_labels_sit_next_to_what_they_name` fails on it);
  moving it left of R11 left no room for `PWR` and was not finished.
- U3's pin-1 dot is 0.35 mm; the others are 0.5 mm. `gen_pcb.py` prints any
  part it found no room to mark.
- The EN pin of U2 floats on purpose; conformal residue or flux leakage there
  can keep the buck off (fail-safe, but a yield risk).
- The fiducials are all toward the J2 end; JLC's panel fiducials are expected
  to carry placement.
- No panel was built (the board is under JLC's 70 mm assembly minimum).
- Rev F's open items that Rev G does not touch still stand: the MINI-1U's
  W.FL antenna and an RSSI survey, D4's 5 V standoff, LED1's current, USB D+/D-
  as plain tracks, no schematic, JLC's DFM not run. Rev F's hot-plug re-run
  item is closed by `tools/sim_hotplug.py`.
- The enclosure is a modelled fit only; nothing was printed.

