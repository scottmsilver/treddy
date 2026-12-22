# CouplerTap Rev F: final JLCPCB quote (assembled) and placement preview

Read live from JLC's signed-in quote pages on 2026-11-29 (UTC), read-only. Nothing
was added to or saved in the cart, and nothing was ordered or paid for. The cart
badge read 0 on every page of every run, and the network guard blocked nothing,
because no ordering request was ever attempted. Two side effects stay in the
account: JLC's board-page NEXT posts `newShoppingCart/temp/pcbGoods/add` (a
temporary record for the SMT flow, not the cart), and the SMT order page shows
"Automatically saved". So each run that got past the board page left an SMT
**project draft** in the account: **10** in all, counting superseded and
verification runs. None reached the cart.

## Inputs (copied to `inputs/`; quoted from these bytes)

| File | sha256 |
|---|---|
| `inputs/CouplerTap-gerbers.zip` | `388fd199e98a38664f2c0da62b62b39882092510c50874c62a6a4b6e8e04239e` |
| `inputs/BOM.csv` | `1e63b4f2f5886974989a30fdb7bd3a9e5d6973083959398bec193a4d5c7cf9f4` |
| `inputs/CPL.csv` | `0853de1b1933fe0dff4f130347d06f491ca1c9a8dc7f1f06fcafbf990d9178ca` |
| `inputs/panel/CouplerTap-panel-gerbers.zip` | `bbea42b10330e1da5d5b323a7e152f595f46774cb5ba9e30de100235a610ce03` |
| `inputs/panel/BOM.csv` | `48df681712dea2611e2481463fbebbc5d65c14e4cde5d7af80396b2eee25cd72` |
| `inputs/panel/CPL.csv` | `bb7ae0f8b352d2241deed453648f9bdf12640636c8bc71939e0a06aeca97d119` |
| `vendor/jlc_quote.py` (Esp32Tap snapshot) | `b299bfed9e7e9074b6af3330fe40b9e31023c80391e8a7a9af6698e3318e351d` |
| `vendor/jlc_rotation_check.py` | `f933a687e232b83b422b82488bcd5f242515c9b30c7f415832643f8099b6650f` |

JLC detected the single board as "4 layer board of 25x38.4mm" and the panel as
"103x97.8mm".

## Prices (USD, Standard PCBA, both sides, ENIG)

| | Customer panel 2x3, 2 panels | Single PCB, 5 | Single PCB, 10 |
|---|---|---|---|
| Boards assembled | **12** | 5 | 10 |
| PCB qty | 5 panels (30 boards made) | 5 | 10 |
| PCB price | 49.10 (engineering 25.00, ENIG 17.80, board 6.30) | 25.20 (offer 8.00, ENIG 17.20) | 31.70 (offer 14.00, ENIG 17.70) |
| Setup | 51.50 | 51.50 | 51.50 |
| Stencil | 16.54 | 16.54 | 16.54 |
| Components (45 lines) | 153.24 | 72.76 | 128.82 |
| Extended-part feeder loading | 69.75 | 69.75 | 69.75 |
| SMT assembly | 7.23 | 3.87 | 6.23 |
| X-ray inspection | 9.96 | 8.25 | 16.50 |
| Packaging | 0.50 | 0.50 | 0.51 |
| Hand-solder / manual / THT | none | none | none |
| Panel, large-size | 0.00 | 0.00 | 0.00 |
| PCBA total | 308.72 | 223.17 | 289.85 |
| **Total (before shipping)** | **357.82** | **248.37** | **321.55** |
| **Per board** | **29.82** | 49.67 | 32.16 |
| With LeadFree HASL instead | 345.32 (−12.50) | 236.27 (−12.10) | 309.15 (−12.40) |
| Assembled weight (price page) | 1.44 kg | 0.733 kg | 1.29 kg |

The build time is PCB 3 days, assembly 3-4 days, both free; the 2-3 day assembly
option is +$49.63. The HASL figures are JLC's own board-page PCB price with HASL
in place of ENIG, with the assembly figures unchanged.

- **Shipping:** JLC shows a shipping price only once the order is in the cart, so
  this quote has none for the assembled weight. The board page estimates **$25.51,
  UPS Express Saver (DDP), 2-4 business days** to the account's default address,
  but at PCB-only weights of 0.21 to 0.32 kg. The assembled weights are listed
  above. **Not obtained.**
- **1 panel (6 boards): not offered.** For a customer panel the PCBA quantity reads
  "Qty from 2 to 5" panels.
- On the single board, Standard PCBA makes JLC add its own rails: "board size is
  modified to be 70.4mm*71mm". These rails must be removed by hand, or with
  JLC's paid depaneling service, which was not priced.
- Customer panel, Edge Rails/Fiducials. The quote uses **Added by Customer**,
  because the KiKit frame already has 5 mm rails, 4 tooling holes and 3 fiducials.
  JLC's default, "Added by JLCPCB", grows the panel to 107.8x103 and raises the
  board line from $6.30 to $6.90.

### The 6x overcount on the panel, and the fix

The first panel run bought **72** ESP32-S3 modules for 2 panels. The BOM upload
page has a choice "File provided as", which defaults to **"Single Piece, pls help
me repeat the data"**. Our panel BOM and CPL already list all six boards
(`REF_0..REF_5`), so JLC repeated them six more times: 6 x 6 x 2 = 72. The driver
now clicks **"Complete File, just proceed with my own files"** for the panel. JLC
then shows "Complete File" and buys **U1 x 12**. The single board has no such
choice.

`check_u1_quantity` now makes the driver refuse to go on unless JLC's U1 quantity
equals the boards assembled. U1 is one per board and has no attrition. The final
runs read 12 of 12, 5 of 5 and 10 of 10. The runs with the wrong count are in
`runs-superseded/` and are not quoted.

## Board options

| Option | Page default | Used |
|---|---|---|
| Layers / thickness / material | 4 / 1.6 mm / FR4 TG135 | same |
| Copper | 1 oz outer, 0.5 oz inner | same |
| Specify Stackup | **No** (with Yes, Layer Stackup defaults to "No requirement") | **Yes, JLC04161H-7628** (no price change: single 5 bare HASL is $13.10 either way) |
| Surface finish | HASL (with lead) | ENIG (HASL is quoted as the delta above) |
| Via covering | **Plugged**, locked. Tented, Epoxy Filled & Capped and Copper-paste Filled are greyed out | Plugged ($0) |
| Min via | 0.3 mm/(0.4/0.45 mm) | same |
| Confirm Production file | No | No (not priced) |
| Mark on PCB | Remove Mark | same |
| Electrical test | Flying Probe Fully Test | same |
| Delivery format | Single PCB | Panel by Customer, Column 2, Row 3 / Single PCB |
| PCBA | | Standard, Both Sides, Parts Selection By Customer, Confirm Parts Placement No |

## Parts flags and warnings

- **81 of 81** BOM lines were detected and confirmed in all three runs. Nothing was
  out of stock, and no consignment or "needs confirmation" flag was raised.
- **J1, J2 (C585890)** came back "No Part Selected", the same as on Rev E. Both
  were selected by exactly C585890. JLC showed 965 in stock at $1.49 each for 1+
  and $0.87 for 150+.
- **C10, C15, C23 (C52923, 1 µF 0402)** were left **unticked** with an orange
  warning: "Multiple lines in the BOM have been matched to the same part. Please
  check if the matching is correct." The BOM gives these refs as three lines with
  different comments ("1uF" and "1uF/25V X5R 0402"). Left unticked, JLC asks
  "Project has unselected parts" and offers "Do not place". The driver ticks such
  a row only when JLC's matched LCSC equals the BOM's LCSC for every designator
  in it. All three rows were C52923. The bottom placement list then includes C10,
  C15 and C23, and JLC buys 48 for 36 placements. To avoid the warning, give the
  three lines one comment, or merge them into one BOM line.
- **DFM:** JLC showed no "placements offset from the PCB" warning and no other
  warning. JLC's engineering DFM review happens only after an order, so none was
  obtained.
- The largest component lines, panel x 12 boards: ESP32-S3-MINI-1U-N8 C2980299
  $51.06; RJ45 C585890 x 24 $30.20; TPS3700 C33002 $15.22; G6K relay C47190
  $10.22; TPS70950 C96028 $5.93. There are 27 Extended lines, and the feeder fee
  is $69.75 in every configuration.

## Placement preview (single board, top and bottom)

These were captured in `runs/single-q5-asm5`, at about 81 px/mm, with 20 calibrated
tiles per side. They are copied to `preview/`: top tiles in `preview/`, bottom in
`preview/bottom/`, full views `preview-top-full.png` and `preview-bottom-full.png`,
and annotated crops with KiCad pad 1 ringed in cyan in `preview/crops/`. The
bottom view sits behind the viewer's "Bottom" toggle. It is drawn mirrored, seen
from below, and calibrates itself (sx < 0). The checker's output is
`/usr/bin/python3 tools/jlc_preview_check.py fab/quote-final/preview` →
`preview/jlc_preview_check.txt`, which ends "FAIL: 6 not OK". Every flag was then
judged by eye.

| Part | Side | Checker | Verdict | Correction needed |
|---|---|---|---|---|
| D1 | bottom | OK −1° | OK (cathode) | none |
| D3 | bottom | OK −1° | OK (cathode) | none |
| D8 | bottom | OK +6° | OK | none |
| Q1 | bottom | OK +2° | OK | none |
| **Q2** | bottom | WRONG −82° | **WRONG: turned 90°** (leads top/bottom, pads left/right) | `REV_F_ROTATION_OFFSET_DEG["C190607"]` **180 → 270** |
| Q3 | bottom | OK +8° | OK | none |
| U1 | bottom | OK +3° | OK | none |
| U2 | bottom | OK +11° | OK | none |
| **U3** | bottom | WRONG +97° | **WRONG: turned 90°** (leads left/right, pads top/bottom) | `REV_F_ROTATION_OFFSET_DEG["C15999"]` **270 → 180** |
| U4 | bottom | OK +11° | OK | none |
| U5 | bottom | OK +3° | OK | none |
| U6 | bottom | OK +1° | OK (this confirms the inferred 270) | none |
| U7 | bottom | MISSING | OK by eye: dot level with pin 1, 1.8 mm out, so a neighbour claimed it | none |
| J1 | top | OK −4° | OK. Centroid OK | none |
| J2 | top | MISSING | OK by eye: dot at pad 1, claimed by D5-D7. Centroid OK | none |
| **J3** | top | UNCHECKED | Orientation OK. **Centroid off by 1.47 mm** toward the board edge | `JLC_POSITION_OFFSET_MM["C165948"] = (0.0, -1.46)` |
| LED1 | top | WRONG −177° | OK by eye: "−" on pad 1 (cathode), "+" on the other pad | none |
| LED2 | top | WRONG −177° | OK by eye, same as LED1 | none |

- **Bottom-side sign.** `jlc_preview_check.py` prints Rev E's top-only advice, "add N
  to JLC_ROTATION_OFFSET_DEG", with N measured in the top-view frame. For a bottom
  part the change is **(360 − N) % 360**. The checker printed "add 270" for Q2 and
  "add 90" for U3. The crops show that Q2 needs +90 and U3 needs −90, as seen
  from below. U6 reads OK with its inferred, asymmetric 270, which confirms
  export_fab's convention that offsets add as seen from below. If that convention
  were reversed, U6 would read 180° off.
- **J3 centroid.** JLC draws the receptacle's lead feet at y = −2.57 mm from the KiCad
  origin. The SMD pads are centred at −4.045 mm, so the feet sit wholly beyond the
  pads' front ends. The rear locating holes, at −2.6 mm, fall outside the drawn
  housing. In X the model is centred to within 0.1 mm. The 1.47 mm shift equals the
  distance from the footprint origin to the centre of its pad bounding box
  (−4.77…+1.85 mm, centre −1.46 mm), so JLC is centring its model on that box.
  The correction is in the footprint frame with KiCad Y pointing down, and J3 sits
  at 0°. After the change, re-export and re-check the preview.
- **J1/J2 centroids.** The lead feet sit on pads 1-8 at the 1.27 mm pitch, with under
  0.1 mm error across the pitch. Along the lead they sit about 0.2 mm toward the
  body inside each 2.54 mm pad. No correction is needed
  (`preview/crops/montage-J1J2-pins.png`).
- **Checker misreads, for the record.** On the 0402 LEDs the "−" is under 25 px and
  is dropped, and the "+" is split by the red label so that its vertical stroke
  reads as a minus. Where a mark lies outside the part's courtyard, the
  nearest-courtyard rule gives it to a neighbour, which is what happened with U7,
  and with J2 next to D5-D7.
- K1 is not pending and was not judged here. The checker run lists only pending
  parts. The customer-panel preview was not captured. The panel uses the same placements,
  `REF_N`, through the same `jlc_placement`.

## Recheck after the placement and BOM fixes

The corrections from the table above were applied: `C190607` (Q2) 180 → 270,
`C15999` (U3) 270 → 180, and `JLC_POSITION_OFFSET_MM["C165948"] = (0.0, -1.46)`
(J3). The BOM now has one line per LCSC part (45 lines), so C10/C15/C23 are one
C52923 line with the comment "1uF/25V X5R 0402". The board and Gerbers did not
change (Gerber zip sha256 `388fd199…`, as above). Only the CPL rows for Q2
(0 → 90), U3 (0 → 270) and J3 (Mid Y −21.300 → −19.840 mm) and the BOM changed.

Inputs, copied to `inputs-recheck/` (sha256 in `inputs-recheck/SHA256SUMS`):
BOM `fa31ef74…`, CPL `395e26c7…`, Gerbers `388fd199…`. The run is
`runs-recheck/single-q5-asm5`: single PCB, 5 boards, 5 assembled, with preview
and the same options as `runs/single-q5-asm5`. The driver gained only
`--inputs-dir`, which points it at an `inputs*` snapshot in this directory.

- **BOM:** 45 of 45 parts detected and confirmed. No row was left unticked and
  no "Multiple lines … matched to the same part" warning appeared. U1 was 5
  of 5. The cart badge read 0, and no request was blocked.
- **Price:** **$248.37**, which is unchanged. That is PCB $25.20 plus PCBA
  $223.17, with components (45 items) at $72.76.
- **Checker** (`runs-recheck/single-q5-asm5/preview/jlc_preview_check.txt`):
  Q2 is OK at +9° (it was −82°) and U3 is OK at +6° (it was +97°). The other
  readings match the first capture to within 1°. J2 and U7 read MISSING, and
  LED1 and LED2 read WRONG −178°, which are the same misreads as before.
- **By eye** (`runs-recheck/single-q5-asm5/preview/crops/`): Q2 and U3 have their
  leads on the pads and the dot on pad 1. U7, U6, Q1 and D8 are as before. On
  LED1 and LED2 the "−" is on pad 1. On J1 and J2 the leads are on the pads
  and the dot is at pad 1 (`J2J1-pad1.png`).
- **J3, measured** from tiles 10 and 11. The yellow lead feet span y =
  16.98…17.58 mm, inside the signal pads at 16.53…17.98 mm. Before the fix they
  spanned 18.44…19.03 mm, beyond the pads. Both locating pegs are drawn at
  (2.78, 18.62) and (8.56, 18.62), against holes at (2.775, 18.70) and
  (8.555, 18.70). Centroid: **OK**.

All 18 checklist parts are now OK, and `design.JLC_PREVIEW_PENDING` is empty.
The recheck left one more SMT project draft in the account.

## Could not get

- Shipping for the assembled weights, which JLC shows only in the cart.
- A 1-panel (6-board) assembly quote, because JLC's minimum is 2 panels.
- JLC's engineering DFM, which comes only after an order. "Confirm Production
  file = Yes" was not priced. The SMT pages do call
  `smtGood/getDfmResultFile/V2`, but nothing from it appeared on the pages.
- A preview of the customer panel. The single board was captured instead, as the
  task allowed.

## Files

- `quote_final.py` is the driver; `common.py` holds the shared helpers and the
  network guard. Both use `vendor/jlc_quote.py`. `summarize.py` builds
  `quote.json`. `explore_board.py` and `explore/` are the first read-only probe of
  the board page.
- `runs/panel-q5-asm2`, `runs/single-q5-asm5` (with preview) and
  `runs/single-q10-asm10` are the final runs. Each page is saved as `.txt`,
  `.png` and `.controls.txt`, alongside `quote.json`, `requests.log` and
  `run.log`. `runs-superseded/` holds the attempts that failed or were stopped,
  including the 6x overcount.
- `preview/` holds the tiles, full views, crops, `jlc_preview_check.txt` and
  `verdicts.json`.

### Review (codex, read-only) and what changed

`codex-review.md` lists five findings. All are fixed in `quote_final.py` and
`common.py`, and none of them fired in the runs quoted above: the badge read 0,
SAVE TO CART was disabled, and the U1 counts were read off the U1 row.

1. **Network guard.** It now default-denies any non-GET request whose path names
   cart, order, pay or checkout, unless the exact path is on an allowlist built
   from every endpoint the flow was seen using. `temp/pcbGoods/add` gets through
   once, only while the board-step NEXT has armed it. Checkout and payment paths
   are refused for every method, and any blocked request fails the run. One gap
   remains: Playwright's context routing does not see requests that a service
   worker answers.
2. **`next_step`.** It now needs an exact route. The board button must be
   `#savetocart.saveCart`, and an SMT button must be `.next-btn`. id, class,
   aria-label, title and name are all checked against FORBIDDEN, and an SMT NEXT
   is refused on any page showing SAVE TO CART.
3. **BOM tick.** It now reads the Top and Bottom Designator columns and takes the
   LCSC number only from Matched Part Detail. It needs exactly one LCSC, equal to
   the BOM's for every reference in the row, and exactly one checkbox.
4. **"Do not place".** The click is scoped to the unselected-parts dialog. It is
   not used anyway: the runs pass `--unselected confirm-bom-lcsc`.
5. **U1 check.** It needs exactly one row whose references are the full U1 set,
   with the quantity read from the Qty column. `--pcba-qty` is now required,
   must be at least 1, and must not exceed the PCB qty.

`runs-verify/single-q5-hardened` repeats the single-board, 5-assembled quote
with the hardened driver and gets the same **$248.37**, with 0 requests blocked
and the cart badge at 0. Two earlier attempts failed closed and are in
`runs-superseded/`. In the first, the BOM page's NEXT is `.next-button`, which
is now allowed alongside `.next-btn`. In the second, JLC's part-search dialog
returned "No Result Found" for C585890 once, inside the vendored
`select_unmatched_parts`. That search is a known flake, and the vendored code
was not changed.

### Driver steps after sign-in, as found

1. Board page: "Panel by Customer" shows `Panel Format: Column [ ] Row [ ]`.
   Selecting "Specify Stackup = Yes" opens a "Layer Stackup" dialog: choose the
   stackup, then click its **Confirm**, which is not a `<button>`. The rows for
   Edge Rails, among others, use `<a class="btn">` buttons.
2. NEXT (`#savetocart`, which reads "Next") goes to `/smt-order/?pcbFileNo=…`. Wait
   until the page is idle first: one click made during the price recalculation was
   ignored.
3. NEXT, then the BOM/CPL upload. On a customer panel, set "File provided as" to
   **Complete File**. Then "Process BOM & CPL".
4. Select any "No Part Selected" row by its LCSC number. Tick any rows JLC left
   unticked, but only when the matched LCSC equals the BOM's. Then NEXT goes to
   Component Placements: 2D, and the Top/Bottom toggle.
5. NEXT goes to Quote & Order, which has the charge details, the weight and SAVE
   TO CART. The page is disabled there and read; nothing more is clicked.
