# Treddy Coupler Cost vs. Length Pareto Frontier (`qty = 5` Primary)

Automated placement (`packer.py` + hybrid multi-restart Simulated Annealing `sa_placer.py`), Specctra/Freerouting, KiCad 10 DRC (`kicad-cli pcb drc --refill-zones --severity-all`), IPC-2221B thermal check, and live-calibrated JLCPCB cost sweep across **19 architecture variants × widths (`16.2`–`26.0 mm`)**, preserving inline end-to-end `MJ56881-B011` RJ45 jacks (`J1`, `J2`) across every design.

- **Oracle:** [oracle.py](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/oracle.py) · **Placers:** [packer.py](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/packer.py) & [sa_placer.py](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/sa_placer.py) · **Variants:** [variants.py](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/variants.py) · **Cost Model:** [cost_model.py](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/cost_model.py)
- **Raw Sweep Summary:** [sweep_summary.json](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/sweep_summary.json) · **Live Quotes:** [live_quotes.json](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/live_quotes.json)
- **Interactive Explorer (Offline HTML):** [pareto-frontier.html](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/pareto-frontier.html)

---

## 1. Non-Dominated `qty = 5` Pareto Frontier (Overall)

Only **4 designs** across all **35 DRC-clean passing boards** (`39` total rows including `4` `NO_PASS` hardware walls) are globally non-dominated in `(Length, Qty-5 Cost)`:

| Pareto Rank | Winner ID | Variant | Size (L × W mm) | Stack / Tier | Model Qty-5 (Per Bd) | Model Qty-20 | `+8V_RAW` / `GND` Rise | CLI Cliff (`L − 2.0`) | Artifacts |
| :--- | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :--- | :--- |
| **1 (Shortest Overall)** | **`qfn_c3_ssr_pogo_6l_W16.2_L36.0`** | `qfn_c3_ssr_pogo_6l` | **36.0 × 16.2** | 6L `FB` POFV Std (Pogo) | **$303.15** ($60.63) | $434.50 | `6.96°C` / `2.46°C` | `34.0`: `FAIL_DRC` | [PCB](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_c3_ssr_pogo_6l_W16.2_L36.0/board.kicad_pcb) · [JSON](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_c3_ssr_pogo_6l_W16.2_L36.0/result.json) |
| **2 (Shortest 4L · Pogo)** | **`qfn_s3_ssr_pogo_4l_W26.0_L38.0`** | `qfn_s3_ssr_pogo_4l` | **38.0 × 26.0** | 4L `F` **Economic** (Pogo) | **$140.17** ($28.03) | $301.49 | `2.33°C` / `0.96°C` | `36.0`: `FAIL_ROUTE` | [PCB](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_s3_ssr_pogo_4l_W26.0_L38.0/board.kicad_pcb) · [JSON](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_s3_ssr_pogo_4l_W26.0_L38.0/result.json) |
| **3 (Shortest USB-C 4L)** | **`qfn_s3_ssr_flush_W26.0_L50.0`** | `qfn_s3_ssr_flush` | **50.0 × 26.0** | 4L `F` **Economic** (USB-C) | **$135.69** ($27.14) | $302.34 | `2.38°C` / `1.03°C` | `48.0`: `FAIL_PLACE` | [PCB](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_s3_ssr_flush_W26.0_L50.0/board.kicad_pcb) · [JSON](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_s3_ssr_flush_W26.0_L50.0/result.json) |
| **4 (Lowest Cost)** | **`qfn_s3_W21.5_L80.0`** | `qfn_s3` | **80.0 × 21.5** | 4L `F` **Economic** (USB-C) | **$135.14** ($27.03) | **$293.22** | `2.38°C` / `1.57°C` | `78.0`: `FAIL_ROUTE` | [PCB](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_s3_W21.5_L80.0/board.kicad_pcb) · [JSON](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_s3_W21.5_L80.0/result.json) |

### Inline Tag-Connect Pogo + Ultra-Compact Breakthrough (`7` Verified Winners)

Replacing the on-board USB-C receptacle, ESD array, VBUS detect MOSFET, and reset/boot switches with a 6-pad `TC2030-IDC-NL` pogo flash footprint plus miniature `SSOP-4` PhotoMOS SSRs, `2016` crystal, Johanson chip antenna, `0603` fuse, `SOD-323` diodes, `0805` buck inductor, and `SC-70` supervisor shrinks every inline width dramatically while keeping Economic 4-layer PCBA (`$140.17` qty-5):

| Variant / Width Slice | Board Size (L × W mm) | Stack / Tier | Model Qty-5 | Model Qty-20 | Area (`mm²`) | Improvement vs. USB-C Baseline |
| :--- | :---: | :---: | :---: | :---: | :---: | :--- |
| `qfn_c3_ssr_pogo_6l` (`16.2 mm`) | **36.0 × 16.2** | 6L `FB` POFV | **$303.15** | $434.50 | **583.2** | **-6.0 mm** & **-$10.35** vs `42.0 × 16.2` USB-C 6L (`-9.2 mm` vs `TreddyH`) |
| `qfn_s3_ssr_pogo_6l` (`16.2 mm`) | **40.0 × 16.2** | 6L `FB` POFV | **$308.89** | $455.90 | 648.0 | **-2.0 mm** vs `42.0 × 16.2` USB-C 6L while keeping S3FN8 |
| `qfn_s3_ssr_pogo_4l` (`26.0 mm`) | **38.0 × 26.0** | 4L `F` **Economic** | **$140.17** | $301.49 | 988.0 | **-12.0 mm** vs `50.0 × 26.0` USB-C; beats `42.0 × 16.2` 6L by **-4.0 mm** & **-$173.33** |
| `qfn_s3_ssr_pogo_4l_2side` (`21.5 mm`) | **44.0 × 21.5** | 4L `FB` Standard | **$215.57** | $380.69 | 946.0 | **-6.0 mm** vs `50.0 × 21.5` USB-C 2-side |
| `qfn_s3_ssr_pogo_4l` (`21.5 mm`) | **46.0 × 21.5** | 4L `F` **Economic** | **$140.17** | $301.50 | 989.0 | **-16.0 mm** vs `62.0 × 21.5` SA USB-C (`-20.0 mm` vs packer `66.0`) |
| `qfn_s3_ssr_pogo_4l` (`18.2 mm`) | **52.0 × 18.2** | 4L `F` **Economic** | **$140.17** | $301.39 | 946.4 | **-32.0 mm** vs `84.0 × 18.2` USB-C (`-38.0 mm` vs `TreddyI`) |
| `qfn_s3_ssr_pogo_4l` (`16.2 mm`) | **58.0 × 16.2** | 4L `F` **Economic** | **$140.17** | $301.37 | 939.6 | **-22.0 mm** vs `80.0 × 16.2` USB-C |

### Narrow `W = 21.0 mm` 1-Side 4L Horizontal USB-C Limit (`54.0 × 21.0 mm`)

Keeping a **horizontal edge-mount USB-C receptacle (`TYPE-C-31-M-12`, `102.0 mm²`)** on **4L 1-side Economic** (`qfn_s3_ssr_usbc_ultra_4l` — dropping `SW1`/`SW2` via native S3 USB-JTAG plus `SC-70`/`VSON-8`/`0603` shrinks) reaches **`54.0 × 21.0 mm`** (`1134.0 mm²`, `$156.21` qty-5, `0` DRC, `2.38°C`/`1.27°C`) — cutting **`-8.0 mm`** (`-199 mm²`, `-14.9%`) off the previous shortest narrow 1-side USB-C board (`62.0 × 21.5 mm`). At `W = 21.0 mm`, `44.0 × 21.0 mm` (`924.0 mm²`) cannot route on 1 side because `J1 + J2` (`398.8 mm²`) + `J3` (`102.0 mm²`) consume `500.8 mm²` (`54.2%`) of the board in connectors alone, pinching the central `F.Cu` corridor so even 1-side `qfn_s3_ssr_usbc_ultra_4l` clips at `52.0 × 21.0 mm` (`FAIL_DRC: clearance=2`) and `50.0 × 21.0 mm` (`FAIL_ROUTE`), while pogo (`J_PROG`, no USB-C) reaches `46.0 × 21.5 mm` (`989 mm²`) and 4L 2-side pogo reaches `44.0 × 21.5 mm`.

### Vertical Top-Entry USB-C on 4L 1-Side Economic (`qfn_s3_ssr_usbc_vert_4l`, `3` Winners)

Swapping horizontal edge-mount `TYPE-C-31-M-12` (`102.0 mm²`) for vertical top-entry `GT-USB-7051A` (`C2843970`, `9.99 × 6.45 = 64.4 mm²`, `-37.6 mm²` smaller, free `(x, y, rot)` placement on `F.Cu`, Economic tier **`$159.91` qty-5**) pushes USB-C 4L 1-side shorter than 6L POFV (`42.0 × 16.2 mm` @ `$313.50`):

| Width Slice | Board Size (L × W mm) | Stack / Tier | Model Qty-5 | Model Qty-20 | Area (`mm²`) | `+8V_RAW` / `GND` | Improvement vs. Horizontal USB-C |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :--- |
| `W = 26.0 mm` | **40.0 × 26.0** | 4L `F` **Economic** | **$159.91** | $332.32 | **1040.0** | `2.34°C` / `0.95°C` | **-10.0 mm** vs `50.0 × 26.0`; beats `42.0 × 16.2` 6L by **-2.0 mm** & **-$153.59** |
| `W = 24.0 mm` | **44.0 × 24.0** | 4L `F` **Economic** | **$159.91** | $332.36 | **1056.0** | `2.39°C` / `1.27°C` | **-6.0 mm** vs `50.0 × 24.0` (`44 mm` length on 4L 1-side with USB-C) |
| `W = 21.5 mm` | **50.0 × 21.5** | 4L `F` **Economic** | **$159.91** | $332.41 | **1075.0** | `2.39°C` / `1.34°C` | **-12.0 mm** vs `62.0 × 21.5` 1-side; ties `50.0 × 21.5` 2-side Std **-$59.71** cheaper |

---

## 2. Live Read-Only JLCPCB `qty = 5` Quote Validation

Both original `qty = 5` Pareto baselines were exported with real `kicad-cli` Gerbers + Excellon drills + BOM + CPL and quoted end-to-end on `cart.jlcpcb.com` via [live_quote.py](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/live_quote.py) (`cart_always_zero == True`, `blocked_requests_total == 0`):

| Quoted Board ID | BOM Matched | Live PCB | Live PCBA | **Live Total (Qty-5)** | Model Qty-5 | Delta (`Live - Model`) | Live Notes |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :--- |
| **`qfn_s3_ssr_flush_W21.5_L66.0`** | **43 / 43** | $13.00 | $119.25 (`Economic`) | **$132.25** | $135.69 | **-$3.44** | Identical BOM to `W26.0_L50.0` & `W21.5_L62.0`; `$0` panel fee, `0` warnings |
| **`qfn_s3_ssr_6l_W16.2_L42.0`** | **43 / 43** | $87.01 | $198.66 (`Standard`) | **$285.67** | $313.50 | **-$27.83** | `6L` Special Offer `$32.00` applied vs model's non-offer engineering (`$33.00`), `$0` X-ray fee; `0` warnings |

---

## 3. Complete Results Matrix (35 Passing + 4 Non-Passing Walls)

| ID | Variant | L × W (mm) | Stack / Tier | Ext Lines | Bare PCB (Q5) | PCBA (Q5) | Total Qty-5 | Total Qty-20 | `+8V_RAW` / `GND` | Cliff (`L − 2.0`) | Board File |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- | :--- |
| `qfn_c3_ssr_pogo_6l_W16.2_L36.0` | `qfn_c3_ssr_pogo_6l` | 36.0 × 16.2 | 6L `FB` Std | 16 | $106.48 | $196.67 | $303.15 | $434.50 | `6.96°C` / `2.46°C` | `34.0`: `FAIL_DRC` | [board.kicad_pcb](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_c3_ssr_pogo_6l_W16.2_L36.0/board.kicad_pcb) |
| `qfn_s3_ssr_pogo_4l_W26.0_L38.0` | `qfn_s3_ssr_pogo_4l` | 38.0 × 26.0 | 4L `F` Econ | 16 | $13.10 | $127.07 | $140.17 | $301.49 | `2.33°C` / `0.96°C` | `36.0`: `FAIL_ROUTE` | [board.kicad_pcb](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_s3_ssr_pogo_4l_W26.0_L38.0/board.kicad_pcb) |
| `qfn_s3_ssr_pogo_6l_W16.2_L40.0` | `qfn_s3_ssr_pogo_6l` | 40.0 × 16.2 | 6L `FB` Std | 16 | $106.52 | $202.37 | $308.89 | $455.90 | `5.91°C` / `2.32°C` | `38.0`: `FAIL_DRC` | [board.kicad_pcb](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_s3_ssr_pogo_6l_W16.2_L40.0/board.kicad_pcb) |
| `qfn_s3_ssr_6l_W16.2_L42.0` | `qfn_s3_ssr_6l` | 42.0 × 16.2 | 6L `FB` Std | 17 | $106.54 | $206.96 | $313.50 | $465.26 | `9.81°C` / `2.73°C` | `40.0`: `FAIL_PLACE` | [board.kicad_pcb](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_s3_ssr_6l_W16.2_L42.0/board.kicad_pcb) |
| `qfn_s3_ssr_6l_W21.5_L42.0` | `qfn_s3_ssr_6l` | 42.0 × 21.5 | 6L `FB` Std | 17 | $106.68 | $206.96 | $313.64 | $465.84 | `6.65°C` / `1.30°C` | `40.0`: `FAIL_PLACE` | [board.kicad_pcb](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_s3_ssr_6l_W21.5_L42.0/board.kicad_pcb) |
| `qfn_s3_ssr_pogo_4l_2side_W21.5_L44.0` | `qfn_s3_ssr_pogo_4l_2side` | 44.0 × 21.5 | 4L `FB` Std | 16 | $13.20 | $202.37 | $215.57 | $380.69 | `2.10°C` / `1.20°C` | `42.0`: `FAIL_ROUTE` | [board.kicad_pcb](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_s3_ssr_pogo_4l_2side_W21.5_L44.0/board.kicad_pcb) |
| `qfn_s3_ssr_pogo_4l_W21.5_L46.0` | `qfn_s3_ssr_pogo_4l` | 46.0 × 21.5 | 4L `F` Econ | 16 | $13.10 | $127.07 | $140.17 | $301.50 | `2.35°C` / `1.54°C` | `44.0`: `FAIL_ROUTE` | [board.kicad_pcb](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_s3_ssr_pogo_4l_W21.5_L46.0/board.kicad_pcb) |
| `qfn_s3_ssr_flush_W26.0_L50.0` | `qfn_s3_ssr_flush` | 50.0 × 26.0 | 4L `F` Econ | 17 | $13.10 | $122.59 | $135.69 | $302.34 | `2.38°C` / `1.03°C` | `48.0`: `FAIL_PLACE` | [board.kicad_pcb](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_s3_ssr_flush_W26.0_L50.0/board.kicad_pcb) |
| `qfn_s3_ssr_compact_W24.0_L50.0` | `qfn_s3_ssr_compact` | 50.0 × 24.0 | 4L `F` Econ | 18 | $13.10 | $127.29 | $140.39 | $310.63 | `2.35°C` / `0.99°C` | `48.0`: `FAIL_PLACE` | [board.kicad_pcb](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_s3_ssr_compact_W24.0_L50.0/board.kicad_pcb) |
| `qfn_s3_ssr_4l_2side_W21.5_L50.0` | `qfn_s3_ssr_4l_2side` | 50.0 × 21.5 | 4L `FB` Std | 18 | $13.20 | $206.42 | $219.62 | $393.59 | `2.21°C` / `1.17°C` | `48.0`: `FAIL_DRC` | [board.kicad_pcb](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_s3_ssr_4l_2side_W21.5_L50.0/board.kicad_pcb) |
| `qfn_s3_ssr_pogo_4l_W18.2_L52.0` | `qfn_s3_ssr_pogo_4l` | 52.0 × 18.2 | 4L `F` Econ | 16 | $13.10 | $127.07 | $140.17 | $301.39 | `2.36°C` / `2.74°C` | `50.0`: `FAIL_ROUTE` | [board.kicad_pcb](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_s3_ssr_pogo_4l_W18.2_L52.0/board.kicad_pcb) |
| `qfn_s3_ssr_6l_W18.2_L52.0` | `qfn_s3_ssr_6l` | 52.0 × 18.2 | 6L `FB` Std | 17 | $106.71 | $206.96 | $313.67 | $465.95 | `8.58°C` / `2.47°C` | `50.0`: `FAIL_DRC` | [board.kicad_pcb](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_s3_ssr_6l_W18.2_L52.0/board.kicad_pcb) |
| `qfn_s3_ssr_usbc_ultra_4l_W21.0_L54.0` | `qfn_s3_ssr_usbc_ultra_4l` | 54.0 × 21.0 | 4L `F` Econ | 18 | $13.10 | $143.11 | $156.21 | $324.82 | `2.38°C` / `1.27°C` | `52.0`: `FAIL_DRC` | [board.kicad_pcb](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_s3_ssr_usbc_ultra_4l_W21.0_L54.0/board.kicad_pcb) |
| `qfn_s3_ssr_usbc_vert_4l_W26.0_L40.0` | `qfn_s3_ssr_usbc_vert_4l` | 40.0 × 26.0 | 4L `F` Econ | 18 | $13.10 | $146.81 | $159.91 | $332.32 | `2.34°C` / `0.95°C` | `38.0`: `FAIL_ROUTE` | [board.kicad_pcb](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_s3_ssr_usbc_vert_4l_W26.0_L40.0/board.kicad_pcb) |
| `qfn_s3_ssr_usbc_vert_4l_W24.0_L44.0` | `qfn_s3_ssr_usbc_vert_4l` | 44.0 × 24.0 | 4L `F` Econ | 18 | $13.10 | $146.81 | $159.91 | $332.36 | `2.39°C` / `1.27°C` | `42.0`: `FAIL_ROUTE` | [board.kicad_pcb](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_s3_ssr_usbc_vert_4l_W24.0_L44.0/board.kicad_pcb) |
| `qfn_s3_ssr_usbc_vert_4l_W21.5_L50.0` | `qfn_s3_ssr_usbc_vert_4l` | 50.0 × 21.5 | 4L `F` Econ | 18 | $13.10 | $146.81 | $159.91 | $332.41 | `2.39°C` / `1.34°C` | `48.0`: `FAIL_ROUTE` | [board.kicad_pcb](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_s3_ssr_usbc_vert_4l_W21.5_L50.0/board.kicad_pcb) |
| `qfn_s3_ssr_pogo_4l_W16.2_L58.0` | `qfn_s3_ssr_pogo_4l` | 58.0 × 16.2 | 4L `F` Econ | 16 | $13.10 | $127.07 | $140.17 | $301.37 | `2.29°C` / `3.03°C` | `56.0`: `FAIL_ROUTE` | [board.kicad_pcb](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_s3_ssr_pogo_4l_W16.2_L58.0/board.kicad_pcb) |
| `qfn_s3_ssr_flush_W21.5_L62.0` | `qfn_s3_ssr_flush` | 62.0 × 21.5 | 4L `F` Econ | 17 | $13.10 | $122.59 | $135.69 | $302.43 | `2.36°C` / `1.74°C` | `60.0`: `FAIL_ROUTE` | [board.kicad_pcb](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_s3_ssr_flush_W21.5_L62.0/board.kicad_pcb) |
| `qfn_s3_ssr_W21.5_L72.0` | `qfn_s3_ssr` | 72.0 × 21.5 | 4L `F` Econ | 17 | $13.10 | $122.59 | $135.69 | $302.96 | `2.38°C` / `1.37°C` | `70.0`: `FAIL_ROUTE` | [board.kicad_pcb](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_s3_ssr_W21.5_L72.0/board.kicad_pcb) |
| `qfn_s3_hfd_W21.5_L76.0` | `qfn_s3_hfd` | 76.0 × 21.5 | 4L `F` Econ | 18 | $13.10 | $124.39 | $137.49 | $302.16 | `2.38°C` / `1.54°C` | `74.0`: `FAIL_ROUTE` | [board.kicad_pcb](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_s3_hfd_W21.5_L76.0/board.kicad_pcb) |
| `rev_i_std_W21.5_L78.0` | `rev_i_std` | 78.0 × 21.5 | 4L `F` Std | 20 | $13.20 | $183.09 | $196.29 | $389.49 | `2.25°C` / `1.39°C` | `76.0`: `FAIL_ROUTE` | [board.kicad_pcb](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/rev_i_std_W21.5_L78.0/board.kicad_pcb) |
| `qfn_s3_W21.5_L80.0` | `qfn_s3` | 80.0 × 21.5 | 4L `F` Econ | 18 | $13.10 | $122.04 | $135.14 | $293.22 | `2.38°C` / `1.57°C` | `78.0`: `FAIL_ROUTE` | [board.kicad_pcb](file:///home/ssilver/development/precor-9.3x-coupler/hardware/pareto/results/qfn_s3_W21.5_L80.0/board.kicad_pcb) |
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

*Note: All 35 boards measured identical safe via temperatures under 2 A continuous (`via_1a = 2.20°C <= 10.0°C`, `via_2a = 10.61°C <= 20.0°C`) and passed KiCad DRC (`--refill-zones --severity-all`) with `0` violations and `0` unconnected items.*

### Non-Passing Variants (`NO_PASS` — Real Hardware / Footprint Walls)

| Variant | Width(s) | Pack Min | Observed Wall |
| :--- | :---: | :---: | :--- |
| **`econ_wroom`** | `21.5 mm` | `86.0 mm` | `FAIL_DRC` up to `L=124.0 mm`: KiCad `ESP32-S3-WROOM-1U` footprint contains **12 built-in `0.20 mm` thermal drills** on pad 41, violating JLCPCB 4L `>= 0.30 mm` minimum drill (`drill_out_of_range=12`). (`16.2`/`18.2 mm` also cannot fit `19 mm` module width.) |
| **`qfn_c3_ssr`** (4L non-POFV) | `16.2`, `18.2`, `21.5 mm` | `82.0` / `74.0` / `62.0 mm` | `FAIL_ROUTE` (`unrouted: GND`): `ESP32-C3FH4` (`QFN-32`) belly pad `U1.33` is sealed under 4L strict no-via-in-pad rules — solved cleanly by **`qfn_c3_ssr_pogo_6l`** using 6L POFV (`36.0 × 16.2 mm` PASS). |
