# CouplerTap Rev F: early JLCPCB quote (partial)

Status: **partial.** These are board-page prices from JLC's live quote page, read
on 2026-11-28/29 (UTC). The saved browser profile (`~/.cache/jlc-quote/profile`) is
no longer signed in: `https://jlcpcb.com/user-center/` redirects to
`passport.jlcpcb.com/#/login` (`session-check.txt`). JLC only shows the BOM/CPL upload,
part matching, assembly price and placement preview after sign-in, so none of
those were reached. Nothing was added to the cart. The cart badge read 0 on every
page.

## Inputs (snapshot, quoted from these copies)

| File | sha256 |
|---|---|
| `inputs/CouplerTap-gerbers.zip` | `d13aa06babb66365e789f559e8216ba9eb04210541616c1633beb63b0a253811` |
| `inputs/BOM.csv` | `3467d94238d9063e9ab82d017c191a5450db5e1c2a1623e6613220325fb23c84` |
| `inputs/CPL.csv` | `9dc7effcaec84136eb4e4518e0c1b4a4110251c54c1e20956e4d15e139eceb91` |

JLC detected "4 layer board of 25x38.4mm". The CPL has 81 placements: 70 bottom, 11 top.
The BOM has 45 unique LCSC codes, 26 of them Extended.

## Board options used

FR-4, 4 layers, 1.6 mm, FR4 TG135, 1 oz outer and 0.5 oz inner copper, green, and
"Specify Stackup = No". JLC's default 4-layer 1.6 mm stackup is assumed to be
JLC04161H-7628, but the page did not show it. The finish was LeadFree HASL, with
ENIG quoted as a variant. For via covering, the page default is Plugged; **Tented is
greyed out** for this board. The minimum via is the default 0.3 mm/(0.4/0.45). Build
time is 3-4 days. Assembly is Standard PCBA on both sides ("Both Sides").

## Prices (USD, PCB part only)

| Option | Boards | PCB qty | PCBA qty | LeadFree HASL | ENIG | ENIG delta |
|---|---|---|---|---|---|---|
| Bare PCB, 38.4x25, no assembly | 5 | 5 | n/a | **13.10** (offer 8.00 + finish 5.00 + deburr 0.10) | 24.80 | +11.70 |
| Bare PCB, 38.4x25, no assembly | 10 | 10 | n/a | **13.30** (8.00 + 5.10 + 0.20) | 25.00 | +11.70 |
| Single PCB + Standard PCBA (JLC enlarges each board to **70.4x71** with rails) | 5 | 5 | 5 | **13.10** (8.00 + 5.10) | 25.20 | +12.10 |
| Single PCB + Standard PCBA (70.4x71 each) | 10 | 10 | 10 | **19.30** (14.00 + 5.30) | 31.70 | +12.40 |
| Panel by JLCPCB 2x3, V-cut, 5 mm top/bottom rails, 76.8x85 | 30 made, 12 assembled | 5 panels | 2 panels | **34.30** (engineering 25.00 + board 4.10 + finish 5.20) | 46.40 | +12.10 |
| Panel by JLCPCB 2x2, V-cut, 10 mm top/bottom rails, 76.8x70 | 20 made, 8 or 12 assembled | 5 panels | 2 or 3 panels | **33.50** (25.00 + 3.40 + 5.10) | 45.60 | +12.10 |

- The PCB quantity menu starts at 5, and on a panel it counts panels. PCBA quantity
  can be 2 up to the PCB quantity. So the smallest 2x3 order assembles 2 panels
  (12 boards), which covers both "5" and "10". For 2x2, 2 panels give 8 boards and
  3 panels give 12.
- A 2x2 panel with 5 mm rails is 76.8x60. JLC's panel tool refuses it, because a
  panel must be at least 70x70, so the 2x2 quote uses 10 mm rails.
- Shipping estimate: **$25.51, UPS Express Saver (DDP), 2-4 business days** for
  every option. This is at PCB-only weight (0.14 to 0.29 kg). The assembled weight
  will be re-estimated on the final page.
- **Not obtained (needs sign-in):** assembly setup, stencil, feeder or
  extended-part fees, double-side charge, component cost, assembly total,
  per-board assembled cost, stock and consignment flags, DFM warnings and the
  placement preview.
- For scale only, and not a JLC figure: from `bom/JLC-STOCK-SNAPSHOT.json`
  (2026-11-29T01:17Z) catalog tier prices, components cost about $66 for 5 boards
  ($13.28 each) and about $118 for 10 ($11.82 each). That excludes attrition and
  minimum-order quantities. C45783 (C6/C7) and C45403 (L1) are not in that
  snapshot and are not priced.

## DFM / process findings

1. **JLC's "Panel by JLCPCB" offers V-CUT only.** The README's Panel section rules
   out V-cuts: copper is 0.3 mm from the edge where JLC needs 0.4 mm at a V-cut,
   and J1's mouth is 0.07 mm proud at X=0. Both JLC panel quotes above are
   therefore prices for a panel this board should not use. The matching route
   is "Panel by Customer" with the KiKit panel (`tools/panel.py`, `fab/panel/`).
   That panel was not in this snapshot and was not quoted.
2. With a single PCB, Standard PCBA makes JLC grow every board to 70.4x71 mm with
   its own rails ("Edge Rails/Fiducials: Added by JLCPCB"). That is about 5x the
   board area, and the rails have to be removed. The page offers "Depanel boards &
   edge rail before delivery" as a paid option, which was not priced.
3. The page does not offer tented vias. Plugged is the default and is free.
4. The 2x3 panel tool adds 2 fiducials and 2 tooling holes on each rail
   (`runs/p2x3-hasl-q5-asm-b/panel-tool.png`).

## Placement preview / rotation table

**Not captured** (sign-in required). `jlc_preview_check.py` was run on an empty
capture directory to record what is still pending against
`kicad/CouplerTap.kicad_pcb` (sha256 `f6e2c3dc…8e34daff0`), in
`preview-not-captured/jlc_preview_check.txt`:

| Side | Parts pending a JLC preview check | Verdict |
|---|---|---|
| top | J1, J2, J3, LED1, LED2 | NOT CAPTURED |
| bottom | D1, D3, D8, Q1, Q2, Q3, U1, U2, U3, U4, U5, U6, U7 | NOT CAPTURED |

K1, F1, L1 and D4-D7 are not in `design.JLC_PREVIEW_PENDING`. K1 is a Rev E part on
top, already checked on Rev E. For the others the angle cannot go wrong, or they
are unchanged. No corrections can be stated until a capture exists. The Rev F
offsets now in `design.REV_F_ROTATION_OFFSET_DEG` are inferred, not measured.
J1/J2/J3 centroid offsets: not measured.

## How to finish (after someone signs in)

```bash
cd hardware/CouplerTap/fab/quote-early
PY=/path/to/camoufox-venv/bin/python
$PY ../../../Esp32Tap/tools/jlc_quote.py login        # human signs in, once
$PY quote_coupler.py --out runs/full-single-q5  --pcb-qty 5  --pcba-qty 5  --preview
$PY quote_coupler.py --out runs/full-single-q10 --pcb-qty 10 --pcba-qty 10
$PY quote_coupler.py --out runs/full-2x3 --panel 2x3 --pcb-qty 5 --pcba-qty 2
/usr/bin/python3 ../../tools/jlc_preview_check.py runs/full-single-q5/preview
```

The bottom-view control in JLC's preview has not been seen. `quote_coupler.py` tries
`text="Bottom"` and three similar selectors, and logs the viewer's controls to
`preview-controls.txt` so the selector can be fixed (`--bottom-selector`).

## Files

- `quote_coupler.py` is the driver. It imports Esp32Tap `jlc_quote.py` for
  guarded_click, disable_ordering, part selection, preview helpers and the charge
  parser. `explore_common.py` holds shared helpers, including the panel-tool
  "Submit" click (see below). `summarize.py` reads the runs.
  `run_matrix.sh`/`run_matrix2.sh` run the matrices. `check_session.py` tests
  whether the session is still signed in.
- `runs/<name>/`: `1-board.png/.txt`, `2-assembly.png/.txt`, `panel-tool.png/.txt`
  and `quote.json` for each run. `runs-superseded/` keeps the first-pass runs whose
  quantity or rail selectors were wrong.
- `explore*/` holds read-only page dumps used to find the selectors:
  `explore3/tool.png` (panel tool), `explore6/tool-rails.png` (rail options) and
  `explore5/standard-both.png` (Standard, both sides, 70.4x71 notice).

## Notes on the tooling

- The panel tool is an iframe (`/pcb/editor`). Its confirm button reads **Submit**,
  which `guarded_click`'s FORBIDDEN pattern refuses. `confirm_panel_dialog`
  clicks it without guarded_click, but only inside that iframe, only a button
  whose exact text is "Submit", and only while the page URL is `/quote`. It
  closes the dialog and does nothing else.
- On the board page, JLC's step button is `<button id="savetocart">`. It reads
  "SAVE TO CART" until assembly is switched on, then "Next", which CSS
  upper-cases. `disable_ordering` run before assembly was on disabled that button
  for good, so only the final price page is disabled now.
  `next_step` clicks it only under these conditions: the page is
  `https://cart.jlcpcb.com/quote`, the "Standard PCBA Price" block is showing, the
  button is the only one reading exactly Next, and the click goes to that same
  element handle. Later steps require a `/smt-order` path, which has not been
  seen yet. If that path is wrong, the step fails closed.
- `guard_network` logs every non-GET request to `requests.log`. It aborts any
  request whose path looks like add/save/create/submit/place cart or order,
  checkout or payment. In the verification runs nothing was blocked. The
  board-page POSTs are `shoppingCart/calculationGoodsCostsNew`,
  `calculateGoodsFreight`, `smtOrderLimitCheck` and similar price
  calculations.
- `runs-verify/` holds the hardened driver's checks. `p2x3-hardened` ran the panel
  path through Submit and gave the same price ($34.30). `single-q5-to-signin`
  clicked the board NEXT once (cart badge 0) and then stalled on `/quote`,
  because the session is not signed in.
- Codex reviewed the driver (read-only). Fixed: NEXT is now bound to an exact
  page, a single control and one element handle. The panel Submit is now pinned
  to the exact origin, the single `#jlcpcbPanelTool` frame and the dialog's own
  Submit/Cancel pair. The raw `--bottom-selector` override is removed. The
  network guard was added. Left open: the preview's fit-icon click and
  `jlc_quote.select_unmatched_parts`, which clicks Search/Select directly and
  presses Enter in the part-search dialog. Both are in the imported Esp32Tap tool,
  which is outside this task's edit scope.
