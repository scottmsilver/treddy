# JLCPCB Quote & Placement Preview Report — Treddy Rev H

Read-only quote runs executed via [`quote_treddy.py`](quote_treddy.py) on `2026-11-30` (`cart_badge_at_price_page == "0"`, `cart_badge_end == "0"`, `blocked_requests: None`, `warnings: []`). Nothing was saved to cart, ordered, or paid.

## 1. Inputs & Checksums (`SHA256SUMS`)

All uploaded fabrication archives match the generated outputs under `fab/` and `fab/panel/`:

| File | SHA-256 |
|---|---|
| `inputs/Treddy-gerbers.zip` | `358ad1c7494281d8a1332430cef29e6cca8695ee51bc57653c2c334dc5b31a2a` |
| `inputs/BOM.csv` | `520caea95f2219955aac2385217273e9a1d6d0ccd3205f1c02a3dd42e67e3328` |
| `inputs/CPL.csv` | `5d18823a8a24f6686689e0e64d6103de5e7aded9b2ecfeae5eddec06be94ab64` |
| `inputs/panel/Treddy-panel-gerbers.zip` | `db777f21c487f4661d17cc4b2d6e86f549ab61048fae86c32e8b82d78894c400` |
| `inputs/panel/BOM.csv` | `1ed4b92ed43c98754407d25ed0c790a59c20b8b63c888b7cd4a05f40b3ee5482` |
| `inputs/panel/CPL.csv` | `d7cd58b8a5b1f7154edc2bee9bc894329329ad6b4a45c7f84803cc5619f40890` |

LCSC/JLC stock snapshot (`bom/JLC-STOCK-SNAPSHOT.json`) was refreshed on `2026-11-30`: all 46 BOM line items are in stock (lowest stock: `J3 C530612` = 1,512; `C2980299` = 2,309; `C501473` = 3,246).

## 2. Live Stackup & Option Findings

- **`JLC06121H-3313` vs `JLC061211-7628`:** On JLCPCB's live 6-layer quote form, `JLC06121H-3313` is a **0.5 oz** inner-copper stackup (`H` = half oz) and is not offered when `Inner Copper Weight = 1 oz` is selected. At `1.2mm` + `1 oz` inner copper, JLCPCB offers the `JLC061211-*` family (`0.030 mm` finished inner copper, `0.10 mm` `1/1OZ` cores):
  - `JLC061211-3313` has a nominal finished thickness of `1.087 mm` (±10%) and triggers a board thickness mismatch warning against `1.2mm`.
  - **`JLC061211-7628`** has a nominal finished thickness of **`1.202 mm`** (`0.035 mm` outer Cu + `0.203 mm` `7628*1` prepreg + `0.030 mm` L2 + `0.10 mm` core + `0.030 mm` L3 + `0.406 mm` `7628*2` prepreg + `0.030 mm` L4 + `0.10 mm` core + `0.030 mm` L5 + `0.203 mm` `7628*1` prepreg + `0.035 mm` outer Cu) and is accepted with zero thickness warning.
- **`0.2mm/(0.3/0.35mm)` min via rule:** Selecting `0.2mm/(0.3/0.35mm)` min via diameter automatically switches Material Type to `FR4 TG155` and adds `4-Wire Kelvin Test`, whereas `Via Covering = Epoxy Filled & Capped` (POFV) remains **`$0.00`**.
- **Thermal margin at JLC's 30 µm finished inner copper:** Per `tools/pass_through.py --inner-um 30.0`, the `+8V_RAW` pass-through band (`3.475 mm` narrowest at `X = 38.1 mm`) rises **`+5.3 °C`** at `2 A` (`+1.103 mm` width margin below `+10 °C`; vs `+4.1 °C` in the nominal `35 µm` model).

## 3. Quote Comparison (Excluding Shipping)

| Item | Single (`runs/single-q5-asm5-v3`) | 2×3 Panel (`runs/panel-q5-asm2-v2`) |
|---|---|---|
| Format & detected size | Single PCB `16.2 × 52.0 mm` | `Panel by Customer` `2 × 3`, `76.6 × 125.0 mm` |
| Quantities | `5` bare PCBs, `5` assembled boards | `5` panels (`30` PCBs), `2` panels (`12` assembled boards) |
| Stackup & options | `1.2mm`, `ENIG`, `FR4 TG155`, `1 oz` inner, `JLC061211-7628`, `Epoxy Filled & Capped`, `0.2mm/(0.3/0.35mm)` | Same + `Edge Rails/Fiducials: Added by Customer`, `Complete File` |
| Parts detected / confirmed | `46 / 46` (`u1_jlc_qty = 5`) | `46 / 46` (`u1_jlc_qty = 12`) |
| Bare board price (before assembly) | `$101.99` | `$112.30` |
| **PCB Price (price page)** | **`$103.56`** | **`$112.30`** |
| ↳ Special Offer / Board + Eng. fee | `$32.00` Special Offer | `$33.00` Eng. fee + `$6.20` Board |
| ↳ Surface Finish (`ENIG` + area surcharge) | `$17.20` + `$0.17` | `$17.70` |
| ↳ Inner Copper Weight (`1 oz`) | `$16.74` | `$16.94` |
| ↳ Material Type (`FR4 TG155`) | `$3.43` | `$3.55` |
| ↳ Min via `0.2mm` + 4-Wire Kelvin Test | `$17.15` + `$16.87` | `$17.73` + `$17.18` |
| ↳ Via Covering (POFV) | `$0.00` | `$0.00` |
| **Standard PCBA Price (Both Sides)** | **`$221.81`** | **`$299.20`** |
| ↳ Setup Fee + Stencil | `$51.50` + `$16.54` | `$51.50` + `$16.54` |
| ↳ Feeders Loading fee | `$71.30` | `$71.30` |
| ↳ Components (46 items) | `$69.54` | `$141.69` |
| ↳ SMT Assembly | `$4.03` | `$7.35` |
| ↳ X-Ray Inspection + Packaging | `$8.25` + `$0.50` | `$9.96` + `$0.50` |
| ↳ Special components fee (`J3 C530612` @ `$0.0300/pc`) | `$0.15` (`5×`) | `$0.36` (`12×`) |
| Build time included (`$0.00`) | PCB `7-8 days`, PCBA `3-4 days` | PCB `7-8 days`, PCBA `3-4 days` |
| **Total Price (before shipping)** | **`$325.37`** | **`$411.50`** |
| **Effective cost per assembled board** | **`$65.07`** | **`$34.29`** (+ `18` bare spares) |
| Bare-board shipping estimate (`1-board-only`) | `$25.51` (`UPS Express Saver(DDP)`, `0.14 kg`) | `$25.51` (`UPS Express Saver(DDP)`, `0.24 kg`) |
| Final assembled shipping weight (`7-price`) | `615.30 g` | `1.06 kg` |

> **Note on `J3` (`C530612`):** JLCPCB matches `C530612` (`TYPE-C-31-M-22`) automatically and leaves the BOM row unticked with the notice `"The processing of this component is difficult. A special component fee of $0.0300 per piece will be charged."` `quote_treddy.py` verifies exact designator/LCSC agreement before checking the row.

## 4. 2D Placement Preview Verification (`single-q5-asm5-v3`)

Both [`jlc_preview_check.py`](../../tools/jlc_preview_check.py) (automated pixel-to-pad & polarity dot/minus check recorded in [`jlc_preview_check.txt`](jlc_preview_check.txt)) and visual inspection of the full top/bottom captures (`runs/single-q5-asm5-v3/preview-top-full.png`, `runs/single-q5-asm5-v3/preview-bottom-full.png`) and per-part crops (`preview/crops/*.png`) pass with zero rotation or centroid errors (`JLC_PREVIEW_PENDING` is now empty):

| Ref | Side | Checklist / Polarity Check | Visual Crop (`preview/crops/`) | Verdict |
|---|---|---|---|---|
| `D8` | Top | `OK` (`JLC dot toward pad 1`, `-6 deg`) | `D8.png` — cathode dot & package centered on pads | **Verified OK** |
| `J1` | Top | `OK` (`JLC dot toward pad 1`, `+12 deg`) | `J1.png` — MJ56881 8 contacts, shield lugs, and unplated pegs aligned; mouth flush at left overhang | **Verified OK** |
| `J2` | Top | `OK` (`JLC dot toward pad 1`, `+37 deg`) | `J2.png` — MJ56881 contacts, shield lugs, and unplated pegs aligned; mouth flush at right overhang | **Verified OK** |
| `LED1` | Top | `OK` (`JLC minus toward pad 1`, `-4 deg`) | `LED1.png` — green cathode bar/T mark over pad 1 (`K`) | **Verified OK** |
| `LED2` | Top | `OK` (`JLC minus toward pad 1`, `-3 deg`) | `LED2.png` — green cathode bar/T mark over pad 1 (`K`) | **Verified OK** |
| `Q1` | Top | `OK` (`JLC dot toward pad 1`, `-3 deg`) | `Q1.png` — SOT-23 3 leads centered on pads (`G`/`S`/`D`) | **Verified OK** |
| `U6` | Top | `OK` (`JLC dot toward pad 1`, `-1 deg`) | `U6.png` — LTV-217 SOP-4 pin-1 dot on pad 1, leads centered | **Verified OK** |
| `U7` | Top | `OK` (`JLC dot toward pad 1`, `+33 deg`) | `U7.png` — TXU0104RUTR UQFN-12 pin-1 dot at corner pad 1 | **Verified OK** |
| `D1` | Bottom | `OK` (`JLC minus toward pad 1`, `-1 deg`) | Inherited OK from Rev G (`1-to-1` footprint/rotation) | **Verified OK** |
| `D3` | Bottom | `OK` (`JLC minus toward pad 1`, `+0 deg`) | Inherited OK from Rev G | **Verified OK** |
| `J3` | Bottom | `UNCHECKED` (`no JLC mark` drawn) | `J3.png` — USB-C shell body flush with board edge; `(0.0, -1.215)` mm CPL offset lands pins and 4 shell lugs centered on pads | **Verified OK** |
| `Q2` | Bottom | `OK` (`JLC dot toward pad 1`, `+10 deg`) | Inherited OK from Rev G | **Verified OK** |
| `U1` | Bottom | `OK` (`JLC dot toward pad 1`, `+3 deg`) | `preview-bottom-full.png` — ESP32-C6-MINI-1 shield & antenna edge overhang aligned; pin 1 at bottom-right | **Verified OK** |
| `U2` | Bottom | `OK` (`JLC dot toward pad 1`, `+1 deg`) | `U2.png` — TPS62933DRLR SOT-583 pin-1 corner centered on pad 1 (`0.20 mm` POFV vias clear) | **Verified OK** |
| `U3` | Bottom | `OK` (`JLC dot toward pad 1`, `+6 deg`) | `preview-bottom-full.png` — USBLC6-2SC6 SOT-23-6 aligned | **Verified OK** |
| `U4` | Bottom | `OK` (`JLC dot toward pad 1`, `+11 deg`) | `preview-bottom-full.png` — TPS3809K33DBVR SOT-23 aligned | **Verified OK** |
| `L1` | Bottom | Extra eye-check crop | `L1.png` — 3×3×2 mm inductor seated symmetrically over both pads | **Verified OK** |
| `SW1` | Bottom | Extra eye-check crop | `SW1.png` — B3U-1000P tact switch body & gull-wing leads centered on pads | **Verified OK** |
| `SW2` | Bottom | Extra eye-check crop | `SW2.png` — B3U-1000P tact switch body & gull-wing leads centered on pads | **Verified OK** |
