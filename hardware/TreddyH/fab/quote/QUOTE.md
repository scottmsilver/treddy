# JLCPCB Quote & Placement Preview Report — Treddy Rev H

Read-only quote runs executed via [`quote_treddy.py`](quote_treddy.py) on `2026-11-30` (`cart_badge_at_price_page == "0"`, `cart_badge_end == "0"`, `blocked_requests: None`, `warnings: []`). Nothing was saved to cart, ordered, or paid.

> **Ordering Rule — Order the `2 × 3` Panel Only (`Panel by Customer`):**
> Do **not** order single-board PCBA: JLCPCB's single-board PCBA process expands the `52.0 × 16.2 mm` board with short-edge tooling rails that collide with the flush `J1`/`J2` (`MJ56881-B011-HLRN1-C`) overhangs (`-1.40 mm`). Order the **2 × 3 customer panel** (`76.6 × 125.0 mm`, `2 mm` routed slots along the top/bottom edges of each board), set `Edge Rails/Fiducials = Added by Customer`, and enable both `Confirm Production file = Yes` and `Confirm Parts Placement = Yes` on checkout.

## 1. Inputs & Checksums (`SHA256SUMS`)

All uploaded fabrication archives match the generated outputs under `fab/` and `fab/panel/`:

| File | SHA-256 |
|---|---|
| `inputs/Treddy-gerbers.zip` | `aa01955d5f17b7e488c09da1e90bef483e705370cf119f2d4b94e559504ed0df` |
| `inputs/BOM.csv` | `520caea95f2219955aac2385217273e9a1d6d0ccd3205f1c02a3dd42e67e3328` |
| `inputs/CPL.csv` | `b2bd01564d4ab438cca9a45c4743ad7f0f396c36062c85d48d38ccb25d20b9a0` |
| `inputs/panel/Treddy-panel-gerbers.zip` | `7e42ef44bf4a3eb98b841d302beea0a32a0a6ec9a5ff2bd8b81fea25e9135d63` |
| `inputs/panel/BOM.csv` | `1ed4b92ed43c98754407d25ed0c790a59c20b8b63c888b7cd4a05f40b3ee5482` |
| `inputs/panel/CPL.csv` | `6716fde8cfba2eaaf9619a53ccb3ae56252455f7ab118e1951acd5759cdcca3b` |

LCSC/JLC stock snapshot (`bom/JLC-STOCK-SNAPSHOT.json`) verified all 46 BOM line items in stock (lowest stock: `J3 C530612` = 1,512; `C2980299` = 2,309; `C501473` = 3,246).

## 2. Live Stackup & Option Findings

- **`JLC06121H-3313` vs `JLC061211-7628`:** On JLCPCB's live 6-layer quote form, `JLC06121H-3313` is a **0.5 oz** inner-copper stackup (`H` = half oz) and is not offered when `Inner Copper Weight = 1 oz` is selected. At `1.2mm` + `1 oz` inner copper, JLCPCB offers the `JLC061211-*` family (`0.030 mm` finished inner copper, `0.10 mm` `1/1OZ` cores):
  - `JLC061211-3313` (`1.087 mm` nominal) triggers a board thickness mismatch warning against `1.2mm`.
  - **`JLC061211-7628`** has a nominal finished thickness of **`1.202 mm`** (`0.035 mm` outer Cu + `0.203 mm` `7628*1` prepreg + `0.030 mm` L2 + `0.10 mm` core + `0.030 mm` L3 + `0.406 mm` `7628*2` prepreg + `0.030 mm` L4 + `0.10 mm` core + `0.030 mm` L5 + `0.203 mm` `7628*1` prepreg + `0.035 mm` outer Cu) and is accepted with zero thickness warning.
- **PCB Color (`Black` vs `Green`):** Selecting `PCB Color = Black` adds a **`$33.10`** color surcharge on the 6-layer panel (`+$2.76`/assembled board across 12 boards) and works cleanly with `JLC061211-7628` + `1 oz` inner copper + `ENIG`. Selecting `Green` with the exact same Gerbers/BOM/CPL drops the color fee to `$0.00` (`$411.49` pre-flush / `$411.50` baseline total).
- **`0.2mm/(0.3/0.35mm)` min via rule:** Selecting `0.2mm/(0.3/0.35mm)` automatically switches Material Type to `FR4 TG155` and adds `4-Wire Kelvin Test`, whereas `Via Covering = Epoxy Filled & Capped` (POFV) remains **`$0.00`**.
- **Thermal margin at JLC's 30 µm finished inner copper:** Per `tools/pass_through.py --inner-um 30.0`, the `+8V_RAW` pass-through band (`3.517 mm` narrowest at `X = 28.3 mm`) rises **`+5.2 °C`** at `2 A` (`+1.145 mm` width margin below `+10 °C`; vs `+4.1 °C` in the nominal `35 µm` model).

## 3. Live `2 × 3` Panel Quote (`runs/panel-q5-asm2-final`)

| Item | 2×3 Panel (`Black`, `runs/panel-q5-asm2-final`) | Notes (`Green` Comparison) |
|---|---|---|
| Format & detected size | `Panel by Customer` `2 × 3`, `76.6 × 125.0 mm` | Same Gerbers |
| Quantities | `5` panels (`30` PCBs), `2` panels (`12` assembled boards) | `+18` bare spare PCBs |
| Stackup & options | `1.2mm`, `Black`, `ENIG`, `FR4 TG155`, `1 oz` inner, `JLC061211-7628`, `Epoxy Filled & Capped`, `0.2mm/(0.3/0.35mm)`, `Edge Rails/Fiducials: Added by Customer`, `Complete File` | Switch `PCB Color` to `Green` on form to save `$33.10` |
| Parts detected / confirmed | `46 / 46` (`u1_jlc_qty = 12`) | Every row confirmed (`0` warnings) |
| Bare board price (before assembly) | `$145.40` | `$112.30` in `Green` |
| **PCB Price (price page)** | **`$145.40`** | **`$112.30`** (`Green`) |
| ↳ Board + Engineering fee | `$6.20` + `$33.00` | — |
| ↳ Surface Finish (`ENIG`) + Inner Cu (`1 oz`) + TG155 | `$17.70` + `$16.94` + `$3.55` | — |
| ↳ `PCB Color = Black` | `$33.10` | `$0.00` (`Green`) |
| ↳ Min via `0.2mm` + 4-Wire Kelvin Test | `$17.73` + `$17.18` | — |
| ↳ Via Covering (POFV) | `$0.00` | — |
| **Standard PCBA Price (Both Sides)** | **`$299.19`** | — |
| ↳ Setup Fee + Stencil | `$51.50` + `$16.54` | — |
| ↳ Feeders Loading fee | `$71.30` | — |
| ↳ Components (46 items, 12×) | `$141.68` | — |
| ↳ SMT Assembly + X-Ray + Packaging | `$7.35` + `$9.96` + `$0.50` | — |
| ↳ Special components fee (`J3 C530612` @ `$0.0300/pc`) | `$0.36` (`12×`) | — |
| Build time included (`$0.00`) | PCB `7-8 days`, PCBA `3-4 days` | — |
| **Total Price (before shipping)** | **`$444.59`** | **`$411.49`** (`Green`, excl. `$33.10` color fee) |
| **Effective cost per assembled board** | **`$37.05`** (`+ 18` bare spares) | **`$34.29`** (`Green`) |
| Bare-board shipping estimate (`1-board-only`) | `$25.51` (`UPS Express Saver(DDP)`, `0.24 kg`) | — |
| Final assembled shipping weight (`7-price`) | `1.06 kg` | — |

> **Note on `J3` (`C530612`):** JLCPCB matches `C530612` (`TYPE-C-31-M-22`) automatically and leaves the BOM row unticked with the notice `"The processing of this component is difficult. A special component fee of $0.0300 per piece will be charged."` `quote_treddy.py` verifies exact designator/LCSC agreement before checking the row.

## 4. 2D Placement Preview Verification (`single-preview-final` & `panel-q5-asm2-final`)

Both [`jlc_preview_check.py`](../../tools/jlc_preview_check.py) (automated pixel-to-pad & polarity dot/minus check recorded in [`jlc_preview_check.txt`](jlc_preview_check.txt)) and visual inspection of the full top/bottom captures (`runs/single-preview-final/preview-top-full.png`, `runs/single-preview-final/preview-bottom-full.png`, `runs/panel-q5-asm2-final/preview-top-full.png`, `runs/panel-q5-asm2-final/preview-bottom-full.png`) and updated crops (`preview/crops/*.png`) pass with zero rotation or centroid errors (`JLC_PREVIEW_PENDING` is empty):

| Ref | BOM Part (`fab/BOM.csv`) | Side | Checklist / Polarity Check | Visual Inspection | Verdict |
|---|---|---|---|---|---|
| `D8` | `BAT54SW,115` (`SOT-323_SC-70`, `C78606`) | Top | `OK` (`JLC dot toward pad 1`, `-6 deg`) | `preview-top-full.png` & `D8.png` — cathode/pin-1 dot aligned | **Verified OK** |
| `J1` | `MJ56881-B011-HLRN1-C` (`C501473`) | Top | `OK` (`JLC dot toward pad 1`, `+12 deg`) | `preview-top-full.png` & `J1.png` — 8 contacts, shield lugs, NPTH pegs aligned; `-1.40 mm` flush overhang into panel slot | **Verified OK** |
| `J2` | `MJ56881-B011-HLRN1-C` (`C501473`) | Top | `OK` (`JLC dot toward pad 1`, `-5 deg`) | `preview-top-full.png` & `J2.png` — contacts, shield lugs, NPTH pegs aligned; `-1.40 mm` flush overhang into panel slot | **Verified OK** |
| `LED1` | `XL-1005UGC` (`LED_0402`, `C965793`) | Top | `OK` (`JLC minus toward pad 1`, `-5 deg`) | `preview-top-full.png` — inline north-edge LED, cathode bar on East pad 1 | **Verified OK** |
| `LED2` | `XL-1005SURC` (`LED_0402`, `C25503345`) | Top | `OK` (`JLC minus toward pad 1`, `-5 deg`) | `preview-top-full.png` — inline north-edge LED, cathode bar on East pad 1 | **Verified OK** |
| `Q1` | `BC817-40W,115` (`SOT-323_SC-70`, `C75565`) | Top | `OK` (`JLC dot toward pad 1`, `-3 deg`) | `preview-top-full.png` & `Q1.png` — 3 leads centered on pads | **Verified OK** |
| `U6` | `74LVC2G08DC,125` (`VSSOP-8`, `C456135`) | Top | `OK` (`JLC dot toward pad 1`, `-1 deg`) | `preview-top-full.png` — VSSOP-8 pin-1 dot on pad 1, leads centered | **Verified OK** |
| `U7` | `SN74LVC1G126DCKR` (`SOT-353_SC-70-5`, `C88039`) | Top | `OK` (`JLC dot toward pad 1`, `+33 deg`) | `preview-top-full.png` & `U7.png` — SC-70-5 pin-1 dot at pad 1 | **Verified OK** |
| `D6` | `PESD5V0S1BB,115` (`D_SOD-523`, `C97640`) | Top | Extra visual crop (nudged `0.35 mm` with `U6` column) | `preview/crops/D6.png` — bidirectional TVS centered symmetrically over pads | **Verified OK** |
| `D1` | `DSK34` (`D_SOD-123F`, `C41029`) | Bottom | `OK` (`JLC minus toward pad 1`, `-1 deg`) | `preview-bottom-full.png` — cathode bar on East pad 1 | **Verified OK** |
| `D3` | `SMF10A` (`D_SOD-123F`, `C207254`) | Bottom | `OK` (`JLC minus toward pad 1`, `+0 deg`) | `preview-bottom-full.png` — cathode bar on North pad 1 | **Verified OK** |
| `J3` | `TYPE-C-31-M-22` (`C530612`) | Bottom | `UNCHECKED` (`no JLC mark` drawn) | `preview/crops/J3.png` & `preview-bottom-full.png` — flush `1.40 mm` shell overhang aligned across all 16 signal pins and 4 shield lugs | **Verified OK** |
| `Q2` | `2N7002W` (`SOT-323_SC-70`, `C190607`) | Bottom | `OK` (`JLC dot toward pad 1`, `+10 deg`) | `preview-bottom-full.png` — SOT-323 centered on pads | **Verified OK** |
| `U1` | `ESP32-S3-MINI-1U-N8` (`C2980299`) | Bottom | `OK` (`JLC dot toward pad 1`, `+3 deg`) | `preview-bottom-full.png` — shield & W.FL cutout corner aligned over pads | **Verified OK** |
| `U2` | `TPS62933DRLR` (`SOT-583-8`, `C3200405`) | Bottom | `OK` (`JLC dot toward pad 1`, `+1 deg`) | `preview-bottom-full.png` — SOT-583 pin-1 corner centered on pad 1 | **Verified OK** |
| `U3` | `USBLC6-2P6` (`SOT-666`, `C15999`) | Bottom | `OK` (`JLC dot toward pad 1`, `+6 deg`) | `preview-bottom-full.png` — SOT-666 aligned on USB pairs | **Verified OK** |
| `U4` | `TPS3700DDCR` (`SOT-23-6`, `C33002`) | Bottom | `OK` (`JLC dot toward pad 1`, `+11 deg`) | `preview-bottom-full.png` — SOT-23-6 window supervisor aligned | **Verified OK** |
| `L1` / `SW1` / `SW2` | `FTC303020D2R2MBCA` / `B3U-1000P` | Bottom | Extra visual checks | `preview-bottom-full.png` & `L1.png`/`SW1.png`/`SW2.png` — centered on pads | **Verified OK** |
