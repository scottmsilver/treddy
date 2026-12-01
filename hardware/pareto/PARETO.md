# Treddy Coupler Cost vs. Length Pareto Frontier (`qty = 5` Primary)

Automated placement (`packer.py` + hybrid multi-restart Simulated Annealing `sa_placer.py`), Specctra/Freerouting, KiCad 10 DRC (`kicad-cli pcb drc --refill-zones --severity-all`), IPC-2221B thermal check, and live-calibrated JLCPCB cost sweep across **12 architecture variants × widths (`16.2`–`26.0 mm`)**, preserving only the two MJ56881-B011 RJ45 jacks (`J1`, `J2`) across every design.

- **Oracle:** [oracle.py](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/oracle.py) · **Placer:** [packer.py](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/packer.py) & [sa_placer.py](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/sa_placer.py) · **Variants:** [variants.py](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/variants.py) · **Cost Model:** [cost_model.py](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/cost_model.py)
- **Raw Sweep Summary:** [sweep_summary.json](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/sweep_summary.json) · **Live Quotes:** [live_quotes.json](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/live_quotes.json)
- **Interactive Explorer (Offline HTML):** [pareto-frontier.html](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/pareto-frontier.html)

---

## 1. Non-Dominated `qty = 5` Pareto Frontier (Overall)

Only **3 designs** across all **24 DRC-clean passing boards** (`28` total rows including `4` `NO_PASS` hardware walls) are globally non-dominated in `(Length, Qty-5 Cost)`:

| Pareto Rank | Winner ID | Variant | Size (L × W mm) | Layers / Sides | PCBA Tier | Model Qty-5 (Per Board) | Live Reference | Model Qty-20 | `+8V_RAW` / `GND` Rise | CLI Cliff at `L - 2.0` | Artifacts |
| :--- | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- |
| **1 (Shortest Overall)** | **`qfn_s3_ssr_6l_W16.2_L42.0`** | `qfn_s3_ssr_6l` | **42.0 × 16.2** | 6L `FB` (POFV) | Standard | **$313.50** ($62.70) | **$285.67** ($57.13) | $465.26 | `9.81°C` / `2.73°C` | `40.0`: `FAIL_PLACE` (`cannot fit J3 USB-C`) | [PCB](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_s3_ssr_6l_W16.2_L42.0/board.kicad_pcb) · [JSON](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_s3_ssr_6l_W16.2_L42.0/result.json) |
| **2 (Best 4L · 50 mm Goal)** | **`qfn_s3_ssr_flush_W26.0_L50.0`** | `qfn_s3_ssr_flush` | **50.0 × 26.0** | 4L `F` (1-side) | **Economic** | **$135.69** ($27.14) | Same BOM as $132.25 live (`L=66.0`) | $302.34 | `2.38°C` / `1.03°C` | `48.0`: `FAIL_PLACE` (`cannot pack SW2`) | [PCB](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_s3_ssr_flush_W26.0_L50.0/board.kicad_pcb) · [JSON](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_s3_ssr_flush_W26.0_L50.0/result.json) |
| **3 (Lowest Cost)** | **`qfn_s3_W21.5_L80.0`** | `qfn_s3` | **80.0 × 21.5** | 4L `F` (1-side) | **Economic** | **$135.14** ($27.03) | — | **$293.22** | `2.38°C` / `1.57°C` | `78.0`: `FAIL_ROUTE` (`timeout/unrouted`) | [PCB](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_s3_W21.5_L80.0/board.kicad_pcb) · [JSON](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_s3_W21.5_L80.0/result.json) |

### Three Verified `L = 50.0 mm` 4-Layer Architecture Options (`sa_placer.py`)

| Target Use Case | Winner ID | Variant | Size (L × W mm) | Layers / Sides | PCBA Tier | Model Qty-5 (Per Board) | Model Qty-20 | `+8V_RAW` / `GND` Rise | Area (`mm²`) | Artifacts |
| :--- | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- |
| **Cheapest `50.0 mm` 4L (0 BOM changes)** | **`qfn_s3_ssr_flush_W26.0_L50.0`** | `qfn_s3_ssr_flush` | **50.0 × 26.0** | 4L `F` | **Economic** | **$135.69** ($27.14) | $302.34 | `2.38°C` / `1.03°C` | 1300.0 | [PCB](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_s3_ssr_flush_W26.0_L50.0/board.kicad_pcb) · [JSON](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_s3_ssr_flush_W26.0_L50.0/result.json) |
| **Narrower `50.0 mm` 4L Economic (`W = 24.0`)** | **`qfn_s3_ssr_compact_W24.0_L50.0`** | `qfn_s3_ssr_compact` | **50.0 × 24.0** | 4L `F` | **Economic** | **$140.39** ($28.08) | $310.63 | `2.35°C` / `0.99°C` | 1200.0 | [PCB](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_s3_ssr_compact_W24.0_L50.0/board.kicad_pcb) · [JSON](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_s3_ssr_compact_W24.0_L50.0/result.json) |
| **Standard `21.5 mm` Width `50.0 mm` 4L** | **`qfn_s3_ssr_4l_2side_W21.5_L50.0`** | `qfn_s3_ssr_4l_2side` | **50.0 × 21.5** | 4L `FB` | Standard | **$219.62** ($43.92) | $393.59 | `2.21°C` / `1.17°C` | 1075.0 | [PCB](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_s3_ssr_4l_2side_W21.5_L50.0/board.kicad_pcb) · [JSON](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_s3_ssr_4l_2side_W21.5_L50.0/result.json) |

> [!IMPORTANT]
> **Both historical baselines are strictly dominated:**
> - `TreddyI` (`90.0 × 18.2 mm`, 4L Standard, **`$196.16`** qty-5) is beaten by **`qfn_s3_ssr_flush_W26.0_L50.0`** (**40.0 mm shorter** and **$60.47 cheaper**) and at `21.5 mm` width by SA winner **`qfn_s3_ssr_flush_W21.5_L62.0`** (**28.0 mm shorter**, **$135.69**), plus at exact `18.2 mm` width by `qfn_s3_ssr_W18.2_L84.0` (**6.0 mm shorter** and **$60.47 cheaper**).
> - **`50.0 mm` on 4 layers vs. `6L POFV`:** **`qfn_s3_ssr_4l_2side_W21.5_L50.0`** hits `50.0 × 21.5 mm` on 4L Standard for **$219.62** (**-$94.14** vs `6L POFV`), while widening slightly to `24.0–26.0 mm` keeps 1-sided **Economic PCBA** (`$135.69–$140.39` qty-5 — **-$178** vs `6L POFV`)!
> - `TreddyH` (`45.2 × 16.2 mm`, 6L POFV, **`$411.49`** Green 2×3 panel anchor) is beaten by **`qfn_s3_ssr_6l_W16.2_L42.0`** (**3.2 mm shorter** and **$125.82 cheaper** on single-board JLCPCB `qty=5` live quote).

### Key Hardware & Cost Findings
1. **Why QFN-56 + Economic PCBA unlocks the `$132–$140` Knee:** `ESP32-S3-WROOM-1U-N8`, `ESP32-S3-WROOM-1-N8`, and `ESP32-S3-MINI-1U-N8` are all **Standard PCBA Only** on JLCPCB. Swapping to bare **`ESP32-S3FN8`** (`C2913196`, `QFN-56`) + **`GAQY414S`** Solid-State PhotoMOS (`C19188667`) keeps the entire 43-part BOM on 1-sided **Economic PCBA** (`$8.24` setup + `$1.55` stencil).
2. **Why `50.0 mm` Needed `W >= 24.0` (1-side) or `sides="FB"` (2-side):** At `L = 50.0 mm`, dual `MJ56881-B011` jacks consume `28.8 mm` of length, leaving `21.2 mm` X-span between jacks (`456–621 mm²` at `W <= 21.5 mm`) vs. `655.2 mm²` uncompacted F-side courtyard (`util > 1.05`). Widening `1-side` to `26.0 mm` (`760 mm²` free, `util = 0.817`) solves `50.0 mm` with **zero BOM changes**, `compact_bom` (`B3U-1000P`, `SOD-123`, `0805`/`0402`, `TYPE-C-31-M-12`, saving `-110 mm²`) unlocks `50.0 × 24.0 mm` (`util = 0.799`), and `sides="FB"` unlocks `50.0 × 21.5 mm` (`util = 0.446`).
3. **`L = 100.0 mm` Promo Cliff (`+$17.64`–`$18.20`):** Staying `<= 100.0 × 100.0 mm` qualifies for JLCPCB's `$8.00` 4L Special Offer bare PCB (`$13.10` total HASL).

---

## 2. Width-Specific `qty = 5` Frontiers

| Width Slice | Shortest / Pareto Designs | Size (L × W) | Model Qty-5 | Thermal (`+8V_RAW` / `GND`) | CLI Cliff at `L - 2.0` |
| :---: | :--- | :---: | :---: | :---: | :--- |
| **`16.2 mm`** | **`qfn_s3_ssr_6l_W16.2_L42.0`** (6L) | 42.0 × 16.2 | $313.50 (`$285.67` live) | `9.81°C` / `2.73°C` | `40.0`: `FAIL_PLACE` (`J3 USB-C` cannot fit) |
| **`16.2 mm`** | **`qfn_s3_ssr_flush_W16.2_L80.0`** (4L Econ) | 80.0 × 16.2 | **$135.69** | `2.04°C` / `3.53°C` | `78.0`: `FAIL_PLACE` (`C4` cannot pack) |
| **`18.2 mm`** | **`qfn_s3_ssr_6l_W18.2_L52.0`** (6L) | 52.0 × 18.2 | $313.67 | `8.58°C` / `2.47°C` | `50.0`: `FAIL_DRC` (`clearance=2`) |
| **`18.2 mm`** | **`qfn_s3_ssr_W18.2_L84.0`** / `_flush` (4L Econ) | 84.0 × 18.2 | **$135.69** | `2.38°C` / `2.14°C` | `82.0`: `FAIL_ROUTE` |
| **`21.5 mm`** | **`qfn_s3_ssr_6l_W21.5_L42.0`** (6L) | 42.0 × 21.5 | $313.64 | `6.65°C` / `1.30°C` | `40.0`: `FAIL_PLACE` (`J3 USB-C` cannot fit) |
| **`21.5 mm`** | **`qfn_s3_ssr_4l_2side_W21.5_L50.0`** (4L 2-Side) | **50.0 × 21.5** | **$219.62** | `2.21°C` / `1.17°C` | `48.0`: `FAIL_DRC` (`hole_clearance=24`) |
| **`21.5 mm`** | **`qfn_s3_ssr_flush_W21.5_L62.0`** (4L Econ SA) | **62.0 × 21.5** | **$135.69** | `2.36°C` / `1.74°C` | `60.0`: `FAIL_ROUTE` |
| **`21.5 mm`** | **`qfn_s3_W21.5_L80.0`** (4L Econ) | 80.0 × 21.5 | **$135.14** | `2.38°C` / `1.57°C` | `78.0`: `FAIL_ROUTE` |
| **`24.0 mm`** | **`qfn_s3_ssr_compact_W24.0_L50.0`** (4L Econ Compact) | **50.0 × 24.0** | **$140.39** | `2.35°C` / `0.99°C` | `48.0`: `FAIL_PLACE` (`cannot pack C4`) |
| **`26.0 mm`** | **`qfn_s3_ssr_flush_W26.0_L50.0`** (4L Econ Unchanged) | **50.0 × 26.0** | **$135.69** | `2.38°C` / `1.03°C` | `48.0`: `FAIL_PLACE` (`cannot pack SW2`) |

---

## 3. Live Read-Only JLCPCB `qty = 5` Quote Validation

Both original `qty = 5` Pareto baselines were exported with real `kicad-cli` Gerbers + Excellon drills + BOM + CPL and quoted end-to-end on `cart.jlcpcb.com` via [live_quote.py](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/live_quote.py) (`cart_always_zero == True`, `blocked_requests_total == 0`):

| Quoted Board ID | BOM Matched | Live PCB | Live PCBA | **Live Total (Qty-5)** | Model Qty-5 | Delta (`Live - Model`) | Live Notes |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :--- |
| **`qfn_s3_ssr_flush_W21.5_L66.0`** | **43 / 43** | $13.00 | $119.25 (`Economic`) | **$132.25** | $135.69 | **-$3.44** | Identical BOM to `W26.0_L50.0` & `W21.5_L62.0`; `$0` panel fee, `0` warnings |
| **`qfn_s3_ssr_6l_W16.2_L42.0`** | **43 / 43** | $87.01 | $198.66 (`Standard`) | **$285.67** | $313.50 | **-$27.83** | `6L` Special Offer `$32.00` applied vs model's non-offer engineering (`$33.00`), `$0` X-ray fee; `0` warnings |

---

## 4. Complete Results Matrix (24 Passing + 4 Non-Passing Walls)

### All 24 DRC-Clean, Thermally Verified Passing Designs

| ID | Variant | L × W (mm) | Stack / Tier | Ext Lines | Bare PCB (Q5) | PCBA (Q5) | Total Qty-5 | Total Qty-20 | `+8V_RAW` / `GND` | Cliff (`L - 2.0 mm`) | Board File |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- | :--- |
| `qfn_s3_ssr_6l_W16.2_L42.0` | `qfn_s3_ssr_6l` | 42.0 × 16.2 | 6L `FB` Std | 17 | $106.54 | $206.96 | **$313.50** | $465.26 | `9.81°C` / `2.73°C` | `40.0`: `FAIL_PLACE` | [board.kicad_pcb](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_s3_ssr_6l_W16.2_L42.0/board.kicad_pcb) |
| `qfn_s3_ssr_6l_W21.5_L42.0` | `qfn_s3_ssr_6l` | 42.0 × 21.5 | 6L `FB` Std | 17 | $106.68 | $206.96 | $313.64 | $465.84 | `6.65°C` / `1.30°C` | `40.0`: `FAIL_PLACE` | [board.kicad_pcb](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_s3_ssr_6l_W21.5_L42.0/board.kicad_pcb) |
| `qfn_s3_ssr_flush_W26.0_L50.0` | `qfn_s3_ssr_flush` | **50.0 × 26.0** | 4L `F` Econ | 17 | $13.10 | $122.59 | **$135.69** | $302.34 | `2.38°C` / `1.03°C` | `48.0`: `FAIL_PLACE` | [board.kicad_pcb](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_s3_ssr_flush_W26.0_L50.0/board.kicad_pcb) |
| `qfn_s3_ssr_compact_W24.0_L50.0` | `qfn_s3_ssr_compact` | **50.0 × 24.0** | 4L `F` Econ | 18 | $13.10 | $127.29 | **$140.39** | $310.63 | `2.35°C` / `0.99°C` | `48.0`: `FAIL_PLACE` | [board.kicad_pcb](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_s3_ssr_compact_W24.0_L50.0/board.kicad_pcb) |
| `qfn_s3_ssr_4l_2side_W21.5_L50.0` | `qfn_s3_ssr_4l_2side` | **50.0 × 21.5** | 4L `FB` Std | 18 | $13.20 | $206.42 | **$219.62** | $393.59 | `2.21°C` / `1.17°C` | `48.0`: `FAIL_DRC` | [board.kicad_pcb](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_s3_ssr_4l_2side_W21.5_L50.0/board.kicad_pcb) |
| `qfn_s3_ssr_6l_W18.2_L52.0` | `qfn_s3_ssr_6l` | 52.0 × 18.2 | 6L `FB` Std | 17 | $106.71 | $206.96 | $313.67 | $465.95 | `8.58°C` / `2.47°C` | `50.0`: `FAIL_DRC` | [board.kicad_pcb](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_s3_ssr_6l_W18.2_L52.0/board.kicad_pcb) |
| `qfn_s3_ssr_flush_W21.5_L62.0` | `qfn_s3_ssr_flush` | **62.0 × 21.5** | 4L `F` Econ | 17 | $13.10 | $122.59 | **$135.69** | $302.43 | `2.36°C` / `1.74°C` | `60.0`: `FAIL_ROUTE` | [board.kicad_pcb](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_s3_ssr_flush_W21.5_L62.0/board.kicad_pcb) |
| `qfn_s3_ssr_W21.5_L72.0` | `qfn_s3_ssr` | 72.0 × 21.5 | 4L `F` Econ | 17 | $13.10 | $122.59 | $135.69 | $302.96 | `2.38°C` / `1.37°C` | `70.0`: `FAIL_ROUTE` | [board.kicad_pcb](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_s3_ssr_W21.5_L72.0/board.kicad_pcb) |
| `qfn_s3_hfd_W21.5_L76.0` | `qfn_s3_hfd` | 76.0 × 21.5 | 4L `F` Econ | 18 | $13.10 | $124.39 | $137.49 | $302.16 | `2.38°C` / `1.54°C` | `74.0`: `FAIL_ROUTE` | [board.kicad_pcb](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_s3_hfd_W21.5_L76.0/board.kicad_pcb) |
| `rev_i_std_W21.5_L78.0` | `rev_i_std` | 78.0 × 21.5 | 4L `F` Std | 20 | $13.20 | $183.09 | $196.29 | $389.49 | `2.25°C` / `1.39°C` | `76.0`: `FAIL_ROUTE` | [board.kicad_pcb](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/rev_i_std_W21.5_L78.0/board.kicad_pcb) |
| `qfn_s3_W21.5_L80.0` | `qfn_s3` | 80.0 × 21.5 | 4L `F` Econ | 18 | $13.10 | $122.04 | **$135.14** | **$293.22** | `2.38°C` / `1.57°C` | `78.0`: `FAIL_ROUTE` | [board.kicad_pcb](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_s3_W21.5_L80.0/board.kicad_pcb) |
| `qfn_s3_ssr_flush_W16.2_L80.0` | `qfn_s3_ssr_flush` | 80.0 × 16.2 | 4L `F` Econ | 17 | $13.10 | $122.59 | $135.69 | $302.33 | `2.04°C` / `3.53°C` | `78.0`: `FAIL_PLACE` | [board.kicad_pcb](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_s3_ssr_flush_W16.2_L80.0/board.kicad_pcb) |
| `qfn_s3_ssr_W16.2_L84.0` | `qfn_s3_ssr` | 84.0 × 16.2 | 4L `F` Econ | 17 | $13.10 | $122.59 | $135.69 | $302.50 | `2.39°C` / `3.11°C` | `82.0`: `FAIL_ROUTE` | [board.kicad_pcb](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_s3_ssr_W16.2_L84.0/board.kicad_pcb) |
| `qfn_s3_ssr_W18.2_L84.0` | `qfn_s3_ssr` | 84.0 × 18.2 | 4L `F` Econ | 17 | $13.10 | $122.59 | $135.69 | $302.92 | `2.38°C` / `2.14°C` | `82.0`: `FAIL_ROUTE` | [board.kicad_pcb](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_s3_ssr_W18.2_L84.0/board.kicad_pcb) |
| `qfn_s3_ssr_flush_W18.2_L84.0` | `qfn_s3_ssr_flush` | 84.0 × 18.2 | 4L `F` Econ | 17 | $13.10 | $122.59 | $135.69 | $302.92 | `2.39°C` / `2.16°C` | `82.0`: `FAIL_ROUTE` | [board.kicad_pcb](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_s3_ssr_flush_W18.2_L84.0/board.kicad_pcb) |
| `rev_i_2side_W18.2_L84.0` | `rev_i_2side` | 84.0 × 18.2 | 4L `FB` Std | 15 | $13.20 | $209.76 | $222.96 | $401.40 | `2.38°C` / `1.78°C` | `82.0`: `FAIL_ROUTE` | [board.kicad_pcb](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/rev_i_2side_W18.2_L84.0/board.kicad_pcb) |
| `rev_i_maxbasic_W21.5_L90.0` | `rev_i_maxbasic` | 90.0 × 21.5 | 4L `F` Std | 15 | $13.20 | $175.74 | $188.94 | $368.39 | `2.37°C` / `1.25°C` | `88.0`: `FAIL_ROUTE` | [board.kicad_pcb](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/rev_i_maxbasic_W21.5_L90.0/board.kicad_pcb) |
| `rev_i_2side_W21.5_L96.0` | `rev_i_2side` | 96.0 × 21.5 | 4L `FB` Std | 15 | $13.20 | $209.76 | $222.96 | $402.74 | `2.04°C` / `1.27°C` | `94.0`: `FAIL_ROUTE` | [board.kicad_pcb](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/rev_i_2side_W21.5_L96.0/board.kicad_pcb) |
| `qfn_s3_W18.2_L102.0` | `qfn_s3` | 102.0 × 18.2 | 4L `F` Econ | 18 | $31.36 | $122.04 | $153.40 | $293.56 | `2.37°C` / `2.13°C` | `100.0`: `FAIL_ROUTE` | [board.kicad_pcb](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_s3_W18.2_L102.0/board.kicad_pcb) |
| `qfn_s3_hfd_W18.2_L104.0` | `qfn_s3_hfd` | 104.0 × 18.2 | 4L `F` Econ | 18 | $31.38 | $124.39 | $155.77 | $302.81 | `2.32°C` / `1.85°C` | `102.0`: `FAIL_ROUTE` | [board.kicad_pcb](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_s3_hfd_W18.2_L104.0/board.kicad_pcb) |
| `rev_i_maxbasic_W18.2_L104.0` | `rev_i_maxbasic` | 104.0 × 18.2 | 4L `F` Std | 15 | $31.38 | $175.74 | $207.12 | $368.29 | `2.36°C` / `1.76°C` | `102.0`: `FAIL_DRC` | [board.kicad_pcb](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/rev_i_maxbasic_W18.2_L104.0/board.kicad_pcb) |
| `rev_i_std_W18.2_L106.0` | `rev_i_std` | 106.0 × 18.2 | 4L `F` Std | 20 | $31.41 | $183.09 | $214.50 | $390.12 | `2.36°C` / `1.76°C` | `104.0`: `FAIL_ROUTE` | [board.kicad_pcb](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/rev_i_std_W18.2_L106.0/board.kicad_pcb) |
| `qfn_s3_W16.2_L108.0` | `qfn_s3` | 108.0 × 16.2 | 4L `F` Econ | 18 | $31.29 | $122.04 | $153.33 | $293.29 | `2.34°C` / `2.47°C` | `106.0`: `FAIL_ROUTE` | [board.kicad_pcb](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_s3_W16.2_L108.0/board.kicad_pcb) |
| `qfn_s3_hfd_W16.2_L108.0` | `qfn_s3_hfd` | 108.0 × 16.2 | 4L `F` Econ | 18 | $31.29 | $124.39 | $155.68 | $302.45 | `2.38°C` / `3.04°C` | `106.0`: `FAIL_ROUTE` | [board.kicad_pcb](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_s3_hfd_W16.2_L108.0/board.kicad_pcb) |

*Note: All 24 boards measured identical safe via temperatures under 2 A continuous (`via_1a = 2.20°C <= 10.0°C`, `via_2a = 10.61°C <= 20.0°C`) and passed KiCad DRC (`--refill-zones --severity-all`) with `0` violations and `0` unconnected items.*

### Non-Passing Variants (`NO_PASS` — Real Hardware / Footprint Walls)

| Variant | Width(s) | Pack Min | Observed Wall |
| :--- | :---: | :---: | :--- |
| **`econ_wroom`** | `21.5 mm` | `86.0 mm` | `FAIL_DRC` up to `L=124.0 mm`: KiCad `ESP32-S3-WROOM-1U` footprint contains **12 built-in `0.20 mm` thermal drills** on pad 41, violating JLCPCB 4L `>= 0.30 mm` minimum drill (`drill_out_of_range=12`). (`16.2`/`18.2 mm` also cannot fit `19 mm` module width.) |
| **`qfn_c3_ssr`** | `16.2`, `18.2`, `21.5 mm` | `82.0` / `74.0` / `62.0 mm` | `FAIL_ROUTE` (`unrouted: GND`): `ESP32-C3FH4` (`QFN-32-1EP_5x5mm_P0.5mm_EP3.6x3.6mm`) has a `3.6 × 3.6 mm` thermal belly pad (`U1.33`) sealed in on all 4 corners by `0.5 mm` pitch pins, preventing lateral `GND` escape on 4L under strict non-POFV no-via-in-pad rules. |
