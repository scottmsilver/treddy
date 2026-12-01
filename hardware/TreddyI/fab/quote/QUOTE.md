# JLCPCB Quote & Placement Preview Report — Treddy Rev I

Read-only quote run executed via [`quote_treddy_i.py`](quote_treddy_i.py) on `2026-12-01` (`cart_badge_at_price_page == "0"`, `cart_badge_end == "0"`, `blocked_requests: None` — **0 blocked requests**, **`cart == 0`**). Nothing was saved to cart, ordered, or paid.

## 1. Inputs & Checksums

| File | SHA-256 |
|---|---|
| [`../Treddy-gerbers.zip`](../Treddy-gerbers.zip) | `1bd4c1bc74ade6c33bcac97cf121316388979c4b31f03052c812a8ecfcfcba92` |
| [`../BOM.csv`](../BOM.csv) | `64d6a7cf516b2e2b60fbb3c1fe4d4fdd4c1d0cef19c9f9e388a0a799cffa2f15` |
| [`../CPL.csv`](../CPL.csv) | `40bde9353e2df369587b078c97f7b4238de9d8a048549dfcd04649344e018a5a` |

- `CPL.csv` contains **79** placed components, **100% on `Top` (`F.Cu`)** and **0 on `Bottom` (`B.Cu`)**.
- `BOM.csv` contains **44** unique LCSC line items (**24 Basic**, **20 Extended**).

## 2. Board Options & Economic vs. Standard Tier Findings

- **Detected geometry:** `Detected 4 layer board of 18.2x90mm(0.717x3.543 inches).` (`Single PCB`, no panel).
- **Selected PCB options:** `4 Layers`, `90.0 x 18.2 mm`, `PCB Qty = 5`, `1.6mm`, `Green`, `LeadFree HASL`, `1 oz` outer copper / `0.5 oz` inner copper, `0.3mm/(0.4/0.45mm)` min via hole.
- **Via Covering (`Tented` vs. `Plugged`):** On JLCPCB's live 4-layer quote form, the `Tented` button is disabled (`disabled`); JLCPCB defaults to **`Plugged`** at **`$0.00`** (`Via Covering: $0.00`, no POFV).
- **PCBA Tier (`Economic` → `Standard`):**
  - On the initial PCB/assembly quote page (`2-assembly-green.txt`), `Economic` + `Top Side` + `PCBA Qty = 5` is selectable (`disabled: False`).
  - However, during BOM confirmation (`dialog-confirm-U1-0.png`), **`U1` (`ESP32-S3-MINI-1U-N8`, `C2980299`)** is flagged **`Standard Only`**:
    > *"Due to limits in package (0201), temperature and other certain conditions, this part is only available for Standard PCBA service. Economic PCBA has been chosen. If you want to place this part, please switch to the Standard PCBA. Note: The setup fee is $25 per assembly side for Standard PCBA. The board size would be modified to be 90\*70.2mm for Standard PCBA due to adding two 5mm edge rails on the shorter sides."*
  - Clicking `Switch to Standard PCBA` switches the order to **`Standard` PCBA (`Top Side`, `PCBA Qty = 5`)**.
  - **Note on Standard PCBA size rule (`90 × 70.2 mm`):** Standard PCBA requires both dimensions `>= 70 mm`, so JLCPCB adds edge rails to expand the `18.2 mm` dimension to `70.2 mm`. Because Rev I keeps `J1`, `J2`, and `J3` flush (`0.0 mm` overhang), no connector overhangs past the board edges into tooling rails; enable `Confirm Production file = Yes` and `Confirm Parts Placement = Yes` at checkout to verify the rail breakouts clear `J3` cleanly.

## 3. Live Quote Breakdown (`runs/rev-i-q5`, Qty = 5)

| Item | Amount (USD) | Notes |
|---|---:|---|
| **PCB Price (Bare Board, Qty 5)** | **$13.20** | `4 Layers`, `90.0 × 18.2 mm`, `1.6 mm`, `Green`, `LeadFree HASL`, `1 oz / 0.5 oz` |
| ↳ Special Offer (4-layer base + engineering) | `$8.00` | Includes `3 days` PCB build time (`$0.00`) |
| ↳ Surface Finish (`LeadFree HASL`) + Deburring | `$5.20` | Shown as `$5.10` + `$0.10` on bare-board page (`1-board-only-green.txt`) |
| ↳ Via Covering (`Plugged`, `0.3 mm` min via) | `$0.00` | `Tented` disabled by JLC on 4L; `Plugged` is `$0.00` |
| **Standard PCBA Price (`Top Side`, Qty 5)** | **$182.96** | Switched from `Economic` due to `U1` (`C2980299`) `Standard Only` |
| ↳ Setup / Engineering Fee | `$25.75` | Standard PCBA 1-side setup |
| ↳ Stencil | `$8.27` | Single-sided top stencil |
| ↳ Feeders Loading Fee (Extended-part fees) | `$68.20` | 20 Extended BOM items |
| ↳ Components (44 items, qty 5 + attrition) | `$68.06` | Matches sum of 44 matched BOM lines (`$68.0644`) |
| ↳ SMT Assembly | `$3.77` | `79` placements/board × 5 boards = `395` joints/placements |
| ↳ X-Ray Inspection | `$8.25` | Standard PCBA inspection |
| ↳ Packaging Fee | `$0.51` | Standard packaging |
| ↳ Special Components Fee (`J3 C530612`) | `$0.15` | `$0.0300/pc` × 5 |
| ↳ Panel / Large Size | `$0.00` | Single PCB (`$0.00` / `$0.00`) |
| ↳ Build Time (`PCB: 3 days`, `PCBA: 3 - 4 days`) | `$0.00` | Expedited `2 - 3 days` optional (`+$49.63`, not selected) |
| **Total Price (before shipping)** | **$196.16** | — |
| **Effective Cost Per Board (Qty 5)** | **$39.23** | `$196.16 / 5` |
| Bare-board shipping estimate (`1-board-only-green.txt`) | `$25.51` | `UPS Express Saver(DDP)`, `2-4 business days`, `0.15 kg` |
| Final assembled weight (`7-price.txt`) | `732.90 g` | Shipping not quoted on `/smt-order` prior to cart |

## 4. BOM Match & Stock Verification

- **Live JLC BOM match (`5-bom-confirmed.txt`):** **`44 / 44`** unique parts detected and confirmed (`selected_by_lcsc = []`, 0 unmatched parts, 0 out-of-stock / shortage alerts, 0 hand-soldering fees).
- Only two rows required explicit checkbox confirmation (`confirmed_rows`):
  - `J3` (`C530612`): `"The processing of this component is difficult. A special component fee of $0.0300 per piece will be charged."` (`$0.15` for qty 5).
  - `U1` (`C2980299`): `Standard Only` notice prompting switch from `Economic` to `Standard PCBA`.
- **Stock verification (`../../bom/JLC-STOCK-SNAPSHOT.json`):** All **44** unique LCSC part numbers are in stock; lowest snapshot stock levels are:
  - `J3` (`C530612`): `1,471`
  - `U1` (`C2980299`): `2,307`
  - `R19` (`C270623`): `3,013`
  - `J1, J2` (`C501473`): `3,246`
  - `D8` (`C78606`): `3,367`
  - `D3` (`C207254`): `3,662`
  - All remaining 38 lines have `>= 5,237` units in stock.

## 5. 2D Placement Preview Verification (`preview/top/`)

Captured 10 calibrated 2D tiles (`preview/top/tile0.png`..`tile9.png`) plus full-board overview (`runs/rev-i-q5/preview-top-full.png`) and cropped part views (`preview/crops/*.png`).

### Automated `jlc_preview_check.py` Result ([`jlc_preview_check.txt`](jlc_preview_check.txt))

Command:
```bash
cd /home/ssilver/development/precor-9.3x-coupler/hardware/TreddyI && /usr/bin/python3 tools/jlc_preview_check.py fab/quote/preview
```
- **Bottom side:** `SKIPPED` (`0 placed components in CPL.csv`).
- **Top side:** **15 / 16** marked checklist parts **`OK`** (`D1 +1°`, `D3 +2°`, `D8 -7°`, `J1 +19°`, `J2 -5°`, `K1 -8°`, `LED1 +1°`, `LED2 +8°`, `Q1 -8°`, `Q2 -8°`, `Q3 -8°`, `U1 -3°`, `U2 +1°`, `U3 -6°`, `U4 -11°`, `U5 -5°`, `U6 -1°`), `J3` `UNCHECKED` (`no JLC mark`, expected), and **`U7` reported `MISSING` (exit code 1)**.
- **Root cause of `U7` `MISSING` in automated script:** JLC's 2D viewer *did* draw `U7`'s magenta pin-1 dot at `(12.789, 15.497)` right next to `U7` pad 1 (`(13.858, 15.515)`). However, `x = 12.789` falls inside `J1`'s courtyard (`(-0.045, 1.455, 12.995, 16.745)`), so `REV_E_CHECK.verdicts` assigns `_box_distance = 0.0` to `J1` vs `0.411 mm` to `U7`, letting `J1` claim `U7`'s dot. Visually and geometrically, `U7`'s dot is `-18.5°` from pad 1 (`1.07 mm` away) — **within tolerance and properly oriented**.

### Visual Inspection of All 23 Orientable / Swapped Parts (`preview/top/` & `preview/crops/`)

| Ref | Part (`LCSC`) | Tile / Crop | Visual & Polarity / Pad Alignment | Fix Needed (`tools/design.py`)? |
|---|---|---|---|---|
| `Q1` | `MMBT3904` (`C20526`, SOT-23) | `tile1.png`, `crops/Q1.png` | 3 leads centered on pads; package dot & magenta pin-1 dot at top-left pad 1 (`-8°`) | **None (OK)** |
| `Q2` | `AO3400A` (`C20917`, SOT-23) | `tile6.png`, `crops/Q2.png` | 3 leads centered on pads; package dot & magenta pin-1 dot at top-left pad 1 (`-8°`) | **None (OK)** |
| `Q3` | `AO3400A` (`C20917`, SOT-23) | `tile1.png`, `crops/Q3.png` | 3 leads centered on pads; package dot & magenta pin-1 dot at bottom-left pad 1 (`-8°`) | **None (OK)** |
| `D1` | `SS34` (`C8678`, D_SMA) | `tile3.png`, `crops/D1.png` | Cathode stripe & magenta `-` on left pad 1, `+` on right pad 2 (`+1°`) | **None (OK)** |
| `D3` | `SMF10A` (`C207254`, D_SOD-123F) | `tile3.png`, `crops/D3.png` | Cathode bar & magenta `-` on left pad 1, `+` on right pad 2 (`+2°`) | **None (OK)** |
| `D4` | `SD05C-01FTG` (`C118264`, D_SOD-323) | `tile1.png`, `crops/D4.png` | Bidirectional TVS centered symmetrically over pads | **None (OK)** |
| `D5` | `PESD5V0S1BB,115` (`C97640`, D_SOD-523) | `tile5.png`, `crops/D5.png` | Bidirectional TVS centered symmetrically over pads | **None (OK)** |
| `D6` | `PESD5V0S1BB,115` (`C97640`, D_SOD-523) | `tile3.png`, `crops/D6.png` | Bidirectional TVS centered symmetrically over pads | **None (OK)** |
| `D7` | `PESD5V0S1BB,115` (`C97640`, D_SOD-523) | `tile5.png`, `crops/D7.png` | Bidirectional TVS centered symmetrically over pads | **None (OK)** |
| `D8` | `BAT54SW,115` (`C78606`, SOT-323) | `tile1.png`, `crops/D8.png` | 3 leads centered on pads; package dot & magenta pin-1 dot at bottom-right pad 1 (`-7°`) | **None (OK)** |
| `LED1` | `KT-0603W` (`C2290`, LED_0603) | `tile0.png`, `crops/LED1.png` | Cathode magenta `-` on left pad 1, `+` on right pad 2 (`+1°`) | **None (OK)** |
| `LED2` | `KT-0603R` (`C2286`, LED_0603) | `tile0.png`, `crops/LED2.png` | Cathode magenta `-` on left pad 1, `+` on right pad 2 (`+8°`) | **None (OK)** |
| `J1` | `MJ56881-B011-HLRN1-C` (`C501473`) | `tile0.png`, `crops/J1.png` | 8 contacts, shield lugs & NPTH pegs centered; mouth flush at `X = 0.0 mm`; dot at pad 1 (`+19°`) | **None (OK)** |
| `J2` | `MJ56881-B011-HLRN1-C` (`C501473`) | `tile4.png`, `crops/J2.png` | 8 contacts, shield lugs & NPTH pegs centered; mouth flush at `X = 90.0 mm`; dot at pad 1 (`-5°`) | **None (OK)** |
| `J3` | `TYPE-C-31-M-22` (`C530612`) | `tile6.png`/`tile7.png`, `crops/J3.png` | All 16 signal pins and 4 shell lugs centered on pads; mouth flush at `Y = 18.2 mm` | **None (OK)** |
| `U1` | `ESP32-S3-MINI-1U-N8` (`C2980299`) | `tile2.png`, `crops/U1.png` | Shield W.FL cutout & magenta pin-1 dot at top-left pad 1 (`-3°`), perimeter pads aligned | **None (OK)** |
| `K1` | `G6K-2F-Y-TR DC5` (`C47190`) | `tile1.png`, `crops/K1.png` | All 8 leads centered on pads; magenta pin-1 dot at bottom-left pad 1 (`-8°`) | **None (OK)** |
| `U2` | `TPS62933DRLR` (`C3200405`, SOT-583-8) | `tile3.png`, `crops/U2.png` | 8 leads centered on pads; package dot & magenta pin-1 dot at top-left pad 1 (`+1°`) | **None (OK)** |
| `U3` | `USBLC6-2P6` (`C15999`, SOT-666) | `tile1.png`, `crops/U3.png` | 6 leads centered on pads; magenta pin-1 dot at bottom-left pad 1 (`-6°`) | **None (OK)** |
| `U4` | `TPS3700DDCR` (`C33002`, SOT-23-6) | `tile8.png`, `crops/U4.png` | 6 leads centered on pads; package dot & magenta pin-1 dot at top-left pad 1 (`-11°`) | **None (OK)** |
| `U5` | `TPS70950DBVR` (`C96028`, SOT-23-5) | `tile3.png`, `crops/U5.png` | 3 leads right / 2 leads left centered on pads; package dot & magenta pin-1 dot at bottom-right pad 1 (`-5°`) | **None (OK)** |
| `U6` | `74LVC2G08DC,125` (`C456135`, VSSOP-8) | `tile0.png`, `crops/U6.png` | 8 leads centered on pads; magenta pin-1 dot at top-left pad 1 (`-1°`) | **None (OK)** |
| `U7` | `SN74LVC1G126DCKR` (`C88039`, SC-70-5) | `tile5.png`, `crops/U7.png` | 3 leads left / 2 leads right centered on pads; magenta pin-1 dot at top-left pad 1 (`-18.5°` visual; overlaps `J1` courtyard) | **None (OK)** |

## 6. Read-Only Safety Verification

- `blocked_requests`: `None` (**0 blocked requests**).
- `cart_badge_at_price_page`: `"0"`, `cart_badge_end`: `"0"` (**`cart == 0`**).
- All mutating cart/checkout/order/pay HTTP endpoints were guarded by `guard_network` and ordering buttons were disabled on the Quote & Order page via `disable_ordering`.
