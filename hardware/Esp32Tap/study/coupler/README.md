# Coupler-sized Esp32Tap: size study

A study of how small the board can get. Nothing in the Rev E design changes;
it stays on HOLD. `floorplan.py` packs every Rev E part (in the smaller
packages below) onto a coupler-shaped board at its real KiCad courtyard size,
and `floorplan.svg` / `floorplan.json` are its output. Nothing is routed.

## Answer

**Board 38.4 × 25.0 mm, enclosure about 41 × 29 × 23 mm (≈ 27 cm³).**
That is the size of a chunky Cat6 inline coupler (one retail UTP coupler is
32 × 26 × 22.5 mm) and about 1/8 the volume of the Rev E enclosure
(104 × 83.7 × 26.6 mm ≈ 232 cm³).

Layout: the two RJ45 jacks sit back to back on top, mouths facing opposite
ends, the way a coupler is built. A 9.4 mm strip beside them holds the relay
(over the jack seam, next to both pin-6 pads), USB-C, the pin-6/pin-3 ESD and
the LEDs. Everything else is on the bottom.

## What sets each dimension

| Dimension | Set by | Value |
|---|---|---|
| Length | two jack bodies back to back (Molex 44144-0003, 19.0 mm each incl. pads) | 38.4 mm |
| Width | jack width 15.4 mm + G6K relay 9.3 mm (USB-C 9.4 mm shares the strip) | 25.0 mm |
| Height | jack 13.4 mm above board + 1.6 mm board + 4.0 mm module and u.FL below | 19.0 mm + walls |

Dropping USB-C does not shrink this layout, because the relay already sets
the strip width. Moving the relay to the bottom makes the board bigger, not
smaller: the bottom would need about 36 mm of width.

## Part changes (same silicon unless noted)

| Rev E | Coupler | Effect |
|---|---|---|
| U1 ESP32-S3-WROOM-1-N8 (18 × 25.5 + antenna keepout) | ESP32-S3-MINI-1U-N8 (15.4 × 15.4, LCSC C2980299) + u.FL FPC antenna on a side wall | Same ESP32-S3 chip and 8 MB flash. GPIO 4-8, 15-21 and 38 are all exposed, so `pins.rs` keeps its numbers. RF must be re-surveyed (already an open item) |
| all 0603 R/C | 0402 | none electrical |
| Q1 BC817-40, Q2 2N7002, D8 BAT54S (SOT-23) | -W variants (SOT-323) | same dies |
| U6 74LVC2G08 DCT, U7 74LVC1G126 DBV | DCU (VSSOP-8), DCK (SC-70-5) | same dies |
| U3 USBLC6-2SC6 | USBLC6-2P6 (SOT-666) | same die |
| L1 10 µH 4 × 4 mm | 10 µH 3 × 3 mm (Sunlord SWPA3015S) | lower Isat; confirm vs. ~0.6 A peaks; TPS54202 and `buck_averaged.cir` unchanged |
| D1 SS34 (SMA), D3 SMBJ10A (SMB) | SOD-123F equivalents | **different parts**: a SMF-class TVS is ~200 W vs 600 W; `hotplug_ringing.cir` must be re-run |
| F1 1812 PTC, 24 V | 1206 PTC 0.75 A (e.g. K1206L075/16AR) | 16 V rating vs 24 V on an 8 V rail |
| C1/C6/C7 1210, C2/C3 1206 | 1206 / 0805 | check DC-bias derating |
| SW1/SW2 tact switches | pads (USB-JTAG auto-reset covers normal flashing) | tweezers for a stuck boot |
| TP1-TP13 1.5 mm pads | 1.0 mm pads | probe-able, smaller |

Unchanged: K1 (G6K-2F-Y), U2 TPS54202, U4 TPS3700, U5 TPS70950, Q3 AO3400A,
J1/J2 Molex 44144-0003, J3 HRO USB-C, and the whole safety topology in
`tools/design.py`.

## Courtyard fill (from `floorplan.json`)

Top strip 36 %. Bottom: MCU+USB 45 %, power 54 %, supervisor+gates 48 %,
relay drive 45 %. That leaves routing room on a 4-layer board, but it is not
proof. Expect the routed board to come out a little larger than this.

## Shorter variants considered

- **Shorter jacks (MJ56881-B011, LCSC C501473, 14.9 mm deep): ~31 × 25 mm board,
  ~34 × 29 × 23 mm box.** Two catches. Its locating pegs come through the
  board where the module sits. And the bottom side would be ~75 % full, too
  dense to route with confidence. Worth it only after the peg length is checked
  on the drawing.
- **PhotoMOS (CPC1117N, form B) instead of the relay, and no USB-C:** about
  2.6 mm narrower. It changes the safety design: no armature-feedback pole,
  and on-resistance and leakage replace a dry contact. Not recommended.
- **Bare ESP32-S3 QFN + chip antenna:** about 1 cm² smaller, but it brings an
  RF matching layout and loses module certification. Not recommended.

## Consequences

- +8 V/GND pass-through shrinks from ~95 mm to ~20 mm, so drop goes down.
- Pin order is mirrored between back-to-back jacks, as it already is in Rev E
  (jacks on opposite edges). +8 V and GND go to planes, and pins 3-6 need four
  short crossovers.
- Double-sided SMT assembly (JLC Standard PCBA). 38 × 25 mm is below JLC's
  70 mm minimum, so it ships panelized (e.g. 2 × 3), which also settles
  `precor-9_3x-idr`.
- Thermal: ~0.6 W worst case (BLE, relay coil, U5 drop) in ~0.0056 m² of
  enclosure surface gives roughly +11 K. This is an estimate, not a measurement.
- Antenna: the module sits under J1, so it needs the u.FL and an FPC antenna on
  the wall away from the cables. An installed RSSI survey decides.
- This would be Rev F: new placement in `gen_pcb.py`, part edits in
  `design.py`, sim deck updates, and a new enclosure. The Rev E gates
  (DRC, parity, sims, vendor review) all apply again.

## Inline variant (`floorplan_inline.svg` / `floorplan_inline.json`)

The question: can the board be as narrow as one jack? `variant_inline()` puts
J1 | K1 | J2 in a line on top (mouths still at opposite ends, K1 in the seam
between the two signal-pin rows), J3 USB-C on the bottom under J1's mouth, and
everything else on the bottom. It uses the routed Rev F part set and
footprints (`../../../CouplerTap/tools/design.py`, all 98 refs, asserted),
the jack signal pads that overhang the courtyard (1.98 mm on the Molex), the
15 test pads, GAP 0.35 and the same overflow assertions. Bottom groups get
slices in proportion to their courtyard area, so their fills come out equal.

**Answer: it does not get smaller. It trades 9 mm of width for 21-28 mm of
length at about the same board area and volume.**

- The width is 16.0 mm: the jack hold-down copper (15.24 mm) plus 0.3 mm
  edge clearance, and the module (15.4 mm body) needs the same.
- The shortest inline board, 47.8 x 16.0 mm (two 18.87 mm jacks plus K1),
  cannot hold the parts. The bottom would need 693 mm² of courtyard on
  765 mm², a 91 % fill. Today's routed Rev F bottom is 56 %.
- So the board has to grow in length. The extra length opens up seam room on
  top as well, and moving parts up there is the only thing that helps:

| Molex 44144-0003, every region ≤ 55 % | Board | Enclosure | Top seam | Bottom regions | Bottom side |
|---|---|---|---|---|---|
| Today (fills from `variant_coupler`; bottom side from the routed Rev F) | 38.4 x 25.0 | 41.9 x 28.9 x 22.5 (27.2 cm³) | 0.36 | 0.45 / 0.54 / 0.48 / 0.45 | 0.56 |
| Inline as specified (test pads on the bottom) | 66.8 x 16.0 | 69.8 x 19.8 x 22.5 (31.1 cm³) | 0.05 | 0.55 | 0.65 |
| Inline, test pads on top in the seam | **59.8 x 16.0** | **62.8 x 19.8 x 22.5 (28.0 cm³)** | 0.33 | 0.54 | 0.66 |
| Inline, test pads + relay drive on top | 62.3 x 16.0 | 65.3 x 19.8 x 22.5 (29.1 cm³) | 0.54 | 0.38 | 0.57 |

Enclosure rules are `variant_coupler`'s: 1.5 mm walls, +0.8 mm width, and a
height of jack + 1.6 mm board + 4.0 mm below, plus walls and 0.5 mm. The
HRO TYPE-C-31-M-12 is about 3.2 mm tall (drawing value; no 3D model is
installed to check it), so the 4.0 mm bottom budget does not grow.

**Routing.** No region goes over 55 %, but the bottom side as a whole is at
0.63-0.66, against 0.56 on a board that Freerouting already does not always
finish. Every signal between the module end and the far end has to pass a
15.4 mm cross-section. That is plausible on 4 layers only because F.Cu under
the two jack bodies (2 x 16.9 x 15.2 mm) is free for long runs, as Rev F
already uses it. Expect the routing to be no easier than Rev F's.

**Risks.**

- *USB-C under the jack mouth.* J3's four plated shell tabs and two pegs go
  through the board under J1's body. Their F.Cu pads come within 0.26 mm of
  J1's hold-down pads. The tab tips and their solder fillets come up under the
  jack body, so the J3 tab length and the J1 seating standoff must be checked
  on the drawings before this is credible. Otherwise J3 must become a
  connector with an SMD-only shell. Mechanically, the end wall becomes one
  cutout (jack, board edge and USB-C), and the board edge takes the USB
  insertion force. A USB-C overmold (6-7 mm thick, centred about 3.2 mm below
  the board top) reaches up to the board top, where a fat RJ45 boot sits, so
  plan on unplugging J1 to flash. USB does not power the board (VBUS only
  drives the Q2 detect), so the board needs +8 V from J2 while flashing.
- *K1 between the jacks.* K1's pole A (pins 2/3/4) is all on one side.
  Facing J1, CONS6 is 5.3 mm pad to pad (Manhattan) and MOT6 is 25.3 mm, and
  it has to cross under K1. Rev F is 9.0 / 13.8 mm by the same measure
  (12.5 / 20.9 mm routed). That is harmless at 9600 baud, but the seam also
  stretches pins 3/4/5 and the 2 A +8 V/GND pass-through from pads 0.4 mm
  apart to about 25 mm. Planes carry that well enough (a few mΩ on In2).
  But the +8 V island then splits In2 along the seam, so +3V3 from the buck
  at the far end reaches the module only through about 3 mm edge corridors or
  on B.Cu.
- *Antenna.* The MINI-1U sits under J1, with its W.FL connector facing the
  case floor. The case is only 0.4 mm wider than the board on each side, so
  the coax needs a board notch or about 1.5 mm more case width to reach the
  lid. A lid antenna has a 16-19 mm wide lid with an RJ45 plug at each end.
  An FPC of about 30 mm or less keeps roughly 10 mm from each plug. As before,
  an installed RSSI survey decides.

**MJ56881-B011 short jacks.** The peg positions can be read. The footprint
is LCSC's EasyEDA library entry for C501473, converted with easyeda2kicad
and saved as `footprints/RJ45_SMD.pretty/RJ45-SMD_MJ56881-B011-HXRN1-C`:

- Two 1.2 mm holes at (±5.60, -1.05) mm, 10.47 mm behind the mouth.
- 14.91 mm deep, including pads that overhang the courtyard by 1.96 mm.
- The hold-down copper is 15.58 mm wide, so the board is 16.2 mm wide.

EasyEDA's 3D model shows the pegs as about 1.0 mm diameter and 0.8 mm long,
so they do not come out of a 1.6 mm board. It also shows the jack 12.5 mm
tall. Neither number is checked against a HanRun drawing. The holes still go
through, so the module cannot sit on them: U1 moves 2.15 mm along, and J2's
pegs cut the bottom band. Because the bottom sets the length, shorter jacks
only lengthen the seam:

| MJ56881, every region ≤ 55 % | Board | Enclosure |
|---|---|---|
| Inline as specified | 70.4 x 16.2 | 73.4 x 20.0 x 21.6 (31.7 cm³) |
| Test pads on top | 63.9 x 16.2 | 66.9 x 20.0 x 21.6 (28.9 cm³) |
| Test pads + relay drive on top | **55.4 x 16.2** | **58.4 x 20.0 x 21.6 (25.2 cm³)** |

With these jacks, J3's shell-tab pads come within 0.03 mm of J1's hold-down
pads, so they effectively merge. J1's NC hold-downs would have to be tied to
GND, and the tab-under-body question above gets worse.

**Recommendation.** Do not take the inline layout as a size reduction: it
is as big as Rev F and longer. If a narrow box is a hard requirement, the
Molex build with test pads on top (59.8 x 16.0 board, 62.8 x 19.8 x 22.5
case) is the conservative one. The MJ56881 build is the smallest
(55.4 x 16.2, 25.2 cm³), but only after the HanRun drawing confirms peg
depth and height, and the J3 shell tab problem is solved in either case.

## Compact sweep (`floorplan_compact.svg` / `floorplan_compact.json`)

The question: what is the smallest enclosure for Rev F's shape (jacks back to
back on top, U1 under J1), and which part changes buy it? `variant_compact()`
searches the outline in 0.1 mm steps for each knob set. It keeps the smallest
enclosure volume that places every Rev F ref exactly once (asserted; knobs
remove or add refs), with every packed region at or under `MAX_FILL` = 0.55.
It uses the inline variant's rules: GAP 0.35, EDGE 0.3, 1.5 mm walls and a
4.0 mm budget under the board. It also keeps Rev F's jack mouth inset (0.13)
and pin-pad gap (0.4). Blocks of parts may change sides, and the search tries
the fewest moves first. This is a paper study: nothing is routed.

The knobs:

- `jack`: molex, or short (MJ56881).
- `relay_side`: top-strip or bottom.
- `usb`: hro16 (on top or on the bottom), or pads. With pads, J3 and its CC
  pull-downs R4/R5 go. A TC2030-NL (TC2) on the bottom carries VBUS, GND,
  D+, D-, EN and IO0, and the plug reaches it through an ~8 mm hole in the
  enclosure floor. U3, R15/R16, C13/C14 and the VBUS detect stay.
- `test`: pads or tagconnect.
- `power_scale`: 1.0, 0.7, 0.5 or 0.35.
- `relay_ldo`: tps70950 or none. none means a 3 V coil run from +3V3, so U5,
  C15, C16 and R24 go.

That gives 192 knob sets. `PowerSection` takes a real replacement part list.
`TPS62933` is the researched one: 71 mm² of courtyard against 114 mm² today.

Today's parts under these rules come out at 38.4 x 25.3 mm, 41.4 x 29.1 x
22.5 mm, 27.1 cm³. Rev F itself is 38.4 x 25.0, because its K1 courtyard sits
0.06 mm from the edge.

| Changes from today | Board | Enclosure | cm³ | Max fill | K1 to pin 6, CONS / MOT (mm) |
|---|---|---|---|---|---|
| none | 38.4 x 25.3 | 41.4 x 29.1 x 22.5 | 27.1 | 0.50 | 9.3 / 14.1 |
| *Alone:* usb=pads, test=tagconnect, any power_scale, relay_ldo=none | 38.4 x 25.3 | same | 27.1 | ≤ 0.50 | 9.3 / 14.1 |
| *Alone:* HRO J3 on the bottom | 38.8 x 25.3 | 41.8 x 29.1 x 22.5 | 27.4 | 0.53 | 9.5 / 14.3 |
| *Alone:* relay_side=bottom | 38.4 x 24.9 | 41.4 x 28.7 x 24.1 | 28.6 | 0.50 | 2.3 / 2.3 |
| *Alone:* jack=short (pegs keep U1 off them) | 39.1 x 25.6 | 42.1 x 29.4 x 21.6 | 26.7 | 0.46 | 17.6 / 15.5 |
| Molex: relay bottom + usb=pads | 38.5 x 22.9 | 41.5 x 26.7 x 24.1 | 26.7 | 0.54 | 2.3 / 2.4 |
| Molex: + relay_ldo=none + power_scale=0.35 (smallest Molex) | 38.8 x 20.6 | 41.8 x 24.4 x 24.1 | 24.6 | 0.55 | 2.5 / 2.5 |
| Short: relay bottom + usb=pads + power_scale=0.7 (smallest in the sweep) | 39.1 x 20.1 | 42.1 x 23.9 x 23.2 | 23.3 | 0.54 | 19.3 / 8.0 |
| **Realistic**, Molex, relay on top | 38.4 x 25.3 | 41.4 x 29.1 x 22.5 | 27.1 | 0.38 | 9.3 / 14.1 |
| **Realistic**, Molex, relay on the bottom | 39.7 x 20.9 | 42.7 x 24.7 x 24.1 | 25.4 | 0.51 | 2.9 / 3.0 |
| **Realistic**, short, relay on the bottom, pegs keep U1 off | 39.1 x 20.1 | 42.1 x 23.9 x 23.2 | 23.3 | 0.49 | 19.3 / 8.0 |
| **Realistic**, short, relay on top, **pegs over U1** | 30.5 x 25.6 | 33.5 x 29.4 x 21.6 | 21.3 | 0.52 | 13.3 / 11.2 |
| **Realistic**, short, relay on the bottom, **pegs over U1** | 31.0 x 24.1 | 34.0 x 27.9 x 23.2 | 22.0 | 0.55 | 6.1 / 3.3 |

"Realistic" means the TPS62933 power set, `relay_ldo=none`, `usb=pads` (the
user's decision: no USB connector, the TC2030 instead) and the 15 test pads
kept. In every row TC2 lands on the bottom at the J1 end, beside U1, with its
holes under the free top strip. An 8 mm floor hole centred on it reaches the
inner wall face, so either move TC2 about 0.5 mm in from the edge or let the
hole run into the wall corner.

Pareto front (volume against number of knobs changed; test pads kept; pegs
block U1):

| Changes | cm³ |
|---|---|
| none | 27.1 |
| short jack | 26.7 |
| relay bottom + usb=pads | 26.7 |
| short + relay bottom + usb=pads | 24.7 |
| short + relay bottom + usb=pads + power_scale 0.7 | 23.3 |

**What buys it.**

- On its own, no knob shrinks the outline. K1 in the top strip sets the
  width, and the jacks set the length.
- Alone, the short jack is the best single knob, at -0.4 cm³. All of that comes
  from its 0.9 mm lower height (12.5 mm, read from the EasyEDA model). Its pegs
  push U1 off J1, so the board gets *longer*.
- Moving the relay to the bottom only pays off once J3 also leaves the strip.
  `usb=pads` is the way to do that; an HRO on the bottom puts its shell tabs
  under a jack body. The pair is the smallest change that frees the width.
  Each half alone costs volume: K1 is 5.6 mm tall, which adds 1.6 mm (+7 %)
  to the stack. Once the bottom sets the width, power area and the relay LDO
  start to count.
- The realistic Molex build saves 6 % (27.1 → 25.4 cm³), and only with K1 on
  the bottom. The large step, -21 % to 21.3 cm³, needs the short jack with U1
  over its pegs. That holds only if the HanRun drawing shows the pegs stop
  inside the board.

**Caveats.**

- Paper study, unrouted. Fill is courtyard over region area.
- The shelf packer and the proportional slicing cause about ±0.3 mm of noise
  in W. Neighbouring knob sets that should be ordered sometimes swap by a few
  tenths of a cm³.
- The volume does not price layout moves: blocks that move to the top (power,
  MCU/USB passives), LEDs on the bottom (light pipes through the floor), and
  the pin-6 path. The JSON lists the side of every block per row.
- `test=tagconnect` is informational only. A TC2050 has 10 contacts for 15
  test nets, and in practice it saves nothing.
- Every 6-pin USB-C is power-only, so no `usb6` knob. The GCT USB4125 6P
  courtyard is 10.74 mm wide anyway, as wide as the HRO's 10.64.
- The TC2030 uses the KiCad footprint's courtyard, 7.0 x 4.0, not the ~6.1 x
  3.3 research figure. Only its three alignment holes need the top clear. A
  TC2050 keeps its whole courtyard clear on the other side.
- Sink-mount jacks (MJ88, HC-RJ45-055-6) are excluded. They need about
  12.7 x 9 mm board cutouts, so U1 cannot sit under them.
- Pin 6: only a bottom K1 with Molex jacks meets the ~6 mm target (2.3-3.9 mm,
  plus a via). The top-strip K1 is 9.3 / 14.1 mm, as on Rev F. With short
  jacks and pegs blocking, U1 takes the seam and K1 ends up 19 mm from J1's
  pin 6.
- R24 removal with `relay_ldo=none` follows the research note. R24 also pulls
  RELAY_GATE low when U6 is unpowered, so check that before deleting it.
- With usb=pads, TP14/TP15 (EN, IO0) duplicate TC2 contacts. They are kept,
  and dropping them is a small further saving.

## Stacked variant (`floorplan_stack.svg` / `floorplan_stack.json`)

The question: with both boards exactly jack-wide, nothing beside the jacks,
how big is the box? `variant_stack()` uses the chosen single-board parts
(MJ56881 with its pegs allowed over U1, TC2030 instead of USB-C, TPS62933
power, G6K-2F-Y DC5 with the TPS70950 relay LDO kept, every safety part
kept). Board A carries J1/J2 back to back on top. Its bottom holds U1 under
J1, K1 beside it at the pin-6 pads, and the female half of the board-to-board
connector. Board B sits 5.8 mm below. It carries everything else on both
sides, the male half on its top, and TC2 on its bottom facing an ~8 mm floor
hole. It uses the same GAP 0.35, EDGE 0.3, MAX_FILL 0.55, 1.5 mm walls and
+0.5 mm height rule as the compact sweep, and asserts every ref exactly once
and no overlaps on all four faces.

Connector: Hong Cheng 1.27 mm 2x10, HC-PM127-4.3H-2x10PS (C27985222, on A)
and HC-PZ127-7.2L-2x10PS (C41375929, on B). The courtyards are 13.6 x 6.5 and
13.5 x 7.0 (pad span + 0.25 mm). The mated stack is 5.8 ± 0.3 mm and that sets
the gap. K1 needs 5.2 + 0.3 = 5.5. The connector has no alignment features,
so two M2 holes (2.2 mm, 4.5 mm keepout) are part of the packing.

| Stack, W = 16.2 | Board A | Board B | Enclosure L x W x H | cm³ | Max fill | Pins (nets) | Pin 6 CONS / MOT, plan + 1.6 via |
|---|---|---|---|---|---|---|---|
| **M2 standoff through A and B** | **37.3 x 16.2** | 37.3 x 16.2 | **40.3 x 20.0 x 26.1** | **21.1** | 0.53 | 20 (16) | 10.2 / 8.7 |
| same, B shortened | 37.3 x 16.2 | 31.8 x 16.2 | 40.3 x 20.0 x 26.6 | 21.4 | 0.55 | 20 (16) | 10.2 / 8.7 |
| B on floor bosses only, A held by its jacks | 37.2 x 16.2 | 37.2 x 16.2 | 40.2 x 20.0 x 26.6 | 21.4 | 0.44 | 20 (16) | 9.5 / 9.4 |
| same, B shortened | 37.2 x 16.2 | 33.5 x 16.2 | 40.2 x 20.0 x 26.6 | 21.4 | 0.49 | 20 (16) | 9.5 / 9.4 |
| no mounting holes (reference) | 33.0 x 16.2 | 33.0 x 16.2 | 36.0 x 20.0 x 26.6 | 19.1 | 0.50 | 20 (16) | 7.2 / 7.4 |
| 2x8 connector (16 pins), holes through both | 37.3 x 16.2 | 37.3 x 16.2 | 40.3 x 20.0 x 26.1 | 21.1 | 0.52 | **20 > 16** | 10.1 / 9.2 |
| *Single board, same parts* (K1 in the top strip) | 30.5 x 25.8 | – | 33.5 x 29.6 x 21.6 | 21.4 | 0.55 | – | 13.3 / 11.2 (plan) |

Height (headline row): jack 12.5 + A 1.6 + gap 5.8 + B 1.6 + 1.15 under B
(the tallest B-bottom part is a SOT-23) + 2 × 1.5 walls + 0.5 = 26.1 mm. In
the rows at 26.6, the 1206 power caps went to B's bottom (1.6 mm). z of each
face (z = 0 at B's bottom face): B top 1.6, A bottom 7.4, A top 9.0, jack
top 21.5.

Fills (headline): A top 0.39 (the pockets beside the jack pin rows), A
bottom 0.53, B 0.36-0.38 per block. B has room to spare, so shortening it
saves PCB area but not volume, because A's jacks set the enclosure length.

**What sets the length.** On A's bottom, U1 (15.9) + K1 (9.3) + the female
half (6.5) + gaps need 33.0 mm, not the 30.5 of the jacks alone. The mounting
holes add another 4.3 mm. A's ends are jack bodies, so the holes cannot go
"at the board ends" there. They sit beside the pin rows in the seam (x 18.3
and 19.3, at opposite long edges), past U1. That pushes K1 out to x 20.6,
which costs pin-6 length. Floor bosses under B only do no better: an M2 head
needs 3.9 mm under A, and U1 (4.0 mm budget), K1 and the connector cover
nearly all of A's bottom.

**Interconnect (16 nets, 20 pins).** The partition keeps the whole treadmill
path on A: pins 3/4/5/6, the 2 A +8V/GND pass-through, D5-D7, R6-R8 and K1.
A greedy pass then moves the small parts that close a net onto A: R25/TP12
and R26/TP13 (the K1 feedback nets stay on A), U7 + R6 + TP11 (only TX_GATE
crosses instead of ESP_TX, TX_BUF and TX_DRV), TP1/TP2 (UART0), and C10/R13.
That brings the count from 22 nets to 16.

| Net | A side | B side | Pins |
|---|---|---|---|
| GND | J1, J2, U1, K1, U7, D5-D7, C10 | everything | 3 |
| +3V3 | U1, U7, R13, R25, R26 | buck, C8/C9, U6, pull-ups | 2 |
| +8V_RAW | J1, J2 | F1 (< 0.5 A) | 2 |
| +5V_RLY, RELAY_SW | K1 coil | U5 LDO, D4, Q1 | 1 + 1 |
| EN, IO0 | U1 (+ C10/R13 on EN) | TC2, TP14/TP15, R31 | 1 + 1 |
| USB_DP_R, USB_DN_R | U1 | R15/R16, C13/C14 (U3, TC2 beyond) | 1 + 1 |
| VBUS_PRESENT_N | U1 | Q2, R30 | 1 |
| RELAY_CMD, RELAY_PULSE, TX_ENABLE, TREAD_OK_MCU, STATUS_LED | U1 | U6/R23, R35, U6/R27, R32, R11 | 5 |
| TX_GATE | U7 | U6, R28, TP10 | 1 |

EN, IO0 and D± cross because TC2 has to be on B. The 2x8 connector fits only
with one pin per net (single GND and +8V), so it is not recommended.

**Pin 6.** CONS6 runs 8.6 mm and MOT6 7.1 mm in plan, or 10.2 / 8.7 mm with a
1.6 mm via, because K1 is on the other side of A. Without mounting holes it
is 7.2 / 7.4. The single board is 13.3 / 11.2 and Rev F 9.0 / 13.8. The +8V
and GND pass-throughs are 15.6-17.6 mm pad to pad (back-to-back jacks are
mirrored, so each crosses 7 mm of the row). Inline is about 30 mm.

**Caveats.**

- Zero margin at the bottom of the tolerance: the connector is 5.8 ± 0.3, and
  K1 + clearance is 5.5. Confirm the G6K-2F-Y height on Omron's drawing.
  `CouplerTap/enclosure/DIMENSIONS.md` carries a 5.6 mm estimate, and at 5.6
  this connector is too short.
- U1 is budgeted 4.0 mm over its whole footprint (module + W.FL plug +
  cable bend, as in the single board). So under U1, B's top takes only parts
  ≤ 1.5 mm, and the 1206 caps are kept out. The W.FL (MHF III) is lower, but
  its position on the module is not in the footprint. The coax has to leave
  through the 5.8 mm gap to an antenna on a side wall.
- TC2 fits only under U1, so its guide pins have 1.8 mm above B's top
  before they hit the module. Check the TC2030-NL pin protrusion. TC2 sits at
  the J1 end, and its floor hole reaches the end wall.
- LEDs are on B's bottom and need a light pipe or a window in the floor. On
  B's top they would face board A.
- Test pads: TP1/TP2 sit on A's top beside the pin rows and stay reachable.
  The rest are on B's bottom (reachable through the floor area). TP11-TP13
  on A's bottom are reachable only with the boards apart.
- In the holes-through-both layout, C8/C9 (U1 decoupling) did not fit on A
  and sit on B, so the module's local decoupling crosses the connector.
  Reserve room for them on A in a real layout. They fit on A without holes or
  with floor bosses.
- J2's peg holes land under K1's courtyard (its pads stay ≥ 0.3 mm clear) as
  well as under U1.
- Package heights are typical datasheet values, not per MPN. The power
  section reuses Rev F's power nets, which does not matter here because all of
  it is on B. Paper study, unrouted.

## Inline variant, new parts (`floorplan_inline2.svg` / `floorplan_inline2.json`)

`variant_inline2()` re-runs the inline shape (J1 | K1 | J2 on one jack-wide
board, U1 under J1) with the same parts as the stack: TC2030 on the bottom
under free top area, which also removes the J3-under-J1 problem, TPS62933
power, and the TPS70950 kept. Blocks may change side (fewest moves first),
the LEDs stay on top, and the test pads go where the row says. Same rules as
above. No mounting holes are modelled, as in the other single-board rows.

| Board one jack wide | Board | Enclosure L x W x H | cm³ | Max fill | Top blocks | Pin 6 CONS / MOT | +8V / GND pass-through |
|---|---|---|---|---|---|---|---|
| **MJ56881, test pads on the bottom** | **51.9 x 16.2** | **54.9 x 20.0 x 21.6** | **23.7** | 0.53 | LEDs, power | 13.0 / 13.1 | 30.2-32.2 |
| MJ56881, test pads on top | 52.3 x 16.2 | 55.3 x 20.0 x 21.6 | 23.9 | 0.51 | ESD, LEDs, test pads | 13.2 / 13.3 | 30.6-32.6 |
| Molex, test pads on the bottom | 53.5 x 16.0 | 56.5 x 19.8 x 22.5 | 25.2 | 0.55 | ESD, LEDs, MCU/USB | 11.1 / 8.6 | 24.4-26.9 |
| Molex, test pads on top | 55.1 x 16.0 | 58.1 x 19.8 x 22.5 | 25.9 | 0.51 | LEDs, test pads | 11.1 / 10.2 | 26.0-28.5 |

**Thin versus stacked.** The inline MJ56881 board has the same 20.0 mm
width as the stack and is 4.5 mm lower (21.6 vs 26.1), at the cost of 14.6 mm
more length (54.9 vs 40.3) and about 12 % more volume. It has no
board-to-board connector, no LED light pipe, and no zero-margin gap. Its
costs: pin 6 is about 13 mm both ways, because K1's pins 2 and 3 are in one
pad column and the jacks are 25 mm apart, and the +8V/GND pass-through is
about 30 mm on planes instead of about 16. Given "longer is ok, thin is
important", the inline MJ56881 board is the thinner box.

## Inline variant with USB-C on a long side

`python3 floorplan.py inline-usb` (about 2 s) writes `floorplan_inline_usb.json`
and `.svg`. It is `inline2` with Rev F's HRO J3, R4 and R5 back and no TC2030:
J3 sits on top between the jack pin rows, mouth on the y = W long edge, beside
one jack, and K1 takes the rest of the seam. J3's through-hole shell tabs count
as bottom-side obstacles.

| J3 beside | Test pads | Board | Enclosure L x W x H | cm³ | Max fill | Pin 6 CONS / MOT (mm) |
|---|---|---|---|---|---|---|
| J1 | either | no fit: J3's shell tabs land on U1 | | | | |
| J2 | top | 52.5 x 16.2 | 55.5 x 20.0 x 21.6 | 24.0 | 0.50 | 13.7 / 17.3 |
| J2 | bottom | 51.1 x 16.2 | 54.1 x 20.0 x 21.6 | 23.4 | 0.54 | 12.3 / 17.3 |

With test pads on the bottom, the power block moves underneath and the
mcu+usb block comes up top. The enclosure needs a ~12 x 8 mm opening in the
long wall for the plug.

Rev F's J3 under the board (`usb="bottom"`) needs 56.8 mm: its plated shell
tabs need the top clear above them, and the seam is K1's.

`j3_smd=True` swaps in an all-SMD receptacle, Hroparts TYPE-C-31-M-22 (LCSC
C530612, USB4110 pattern, no plated holes; courtyard `J3_SMD_COURTYARD`, about
13.1 x 8.3 mm, mouth on the edge):

| J3 | Test pads | Board | Enclosure L x W x H | cm³ | Max fill | Pin 6 CONS / MOT (mm) |
|---|---|---|---|---|---|---|
| top, beside J1 or J2 | either | 53.6 x 16.2 | 56.6 x 20.0 x 21.6 | 24.4 | 0.49-0.51 | 17.6 / 10.2 or 12.3 / 19.8 |
| bottom, first fit from J1 | top | 50.9 x 16.2 | 53.9 x 20.0 x 21.6 | 23.3 | 0.54 | 12.5 / 12.6 |
| bottom, first fit from J1 | bottom | 49.9 x 16.2 | 52.9 x 20.0 x 21.6 | 22.9 | 0.55 | 12.0 / 12.1 |
| bottom, first fit from J2 | bottom | 50.1 x 16.2 | 53.1 x 20.0 x 21.6 | 22.9 | 0.55 | 12.1 / 12.2 |

The shortest puts J3 under the board at x = 16.3, beside U1; every region is at
the 0.55 limit.

## Reproduce

```bash
python3 hardware/Esp32Tap/study/coupler/floorplan.py   # needs KiCad footprints in /usr/share/kicad/footprints
# also writes floorplan_inline.svg/.json; reads ../../../CouplerTap (design.py, layout.py, kicad/)
python3 hardware/Esp32Tap/study/coupler/floorplan.py compact   # ~3-5 min; writes floorplan_compact.svg/.json
python3 hardware/Esp32Tap/study/coupler/floorplan.py stack     # ~13 min; writes floorplan_stack.svg/.json
python3 hardware/Esp32Tap/study/coupler/floorplan.py inline2   # ~15 s; writes floorplan_inline2.svg/.json
```
