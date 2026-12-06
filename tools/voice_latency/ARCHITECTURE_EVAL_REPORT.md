# Treddy System 2 Architecture Bake-Off — 48-Case Live Evaluation Report

Live head-to-head evaluation run across **48 cases** (4 buckets × 12 cases) against Google Gemini APIs in `146.6 s` via `tools/voice_latency/eval_sys2_architectures.py`.

## 1. Architectures Compared

- **Arch A: `gemini-4-live` ALONE (adaptive, direct `load_and_start_workout`)**
- **Arch B: `gemini-4-live` (adaptive) + `gemini-3.5-flash-lite` REST (`minimal`)**
- **Arch C: `gemini-4-live` (adaptive) + `gemini-3-flash-preview` REST (`minimal`)**
- **Arch D1: Pure REST `gemini-3-flash-preview` (`minimal`, no Live WS)**
- **Arch D2: Pure REST `gemini-4-hydrogen` (`low`, no Live WS)**

> **Latency measurement note:** For Live WebSocket architectures (`Arch A/B/C`), latencies measure warm pre-connected `realtimeInput.text` → first tool call (or first audio for Q&A; plus REST workout JSON time for `Arch B/C` Bucket B). For Pure REST (`Arch D1/D2`), latencies measure `generateContent` HTTP RTT (in production add ~`80–150 ms` local Android TTS start for spoken confirmation/Q&A; tool execution itself starts immediately at REST completion).

## 2. Executive Comparison Scorecard (48 Cases)

| Metric | Arch A (Live Alone) | Arch B (Live + 3.5-FL) | Arch C (Live + 3-Flash) | Arch D1 (REST 3-Flash) | Arch D2 (REST 4-Hydro) |
|---|---:|---:|---:|---:|---:|
| **Overall Strict Pass (48 cases)** | **42/48 (87.5%)** | **40/48 (83.3%)** | **47/48 (97.9%)** | **47/48 (97.9%)** | **48/48 (100.0%)** |
| Bucket A: Unit/Math Tool Hit | 100.0% | 100.0% | 100.0% | 100.0% | 100.0% |
| Bucket A: Exact Numeric Args (±0.15 mph / ±0.5%) | **100.0%** | **100.0%** | **100.0%** | **100.0%** | **100.0%** |
| Bucket A: p50 Latency | 416 ms | 449 ms | 449 ms | 702 ms | 1711 ms |
| Bucket B: Valid JSON Schema | 91.7% | 100.0% | 100.0% | 100.0% | 100.0% |
| Bucket B: Duration ±15% | 58.3% | 50.0% | 91.7% | 91.7% | 100.0% |
| Bucket B: Safe Bounds (pre-clamp) | 91.7% | 83.3% | 100.0% | 100.0% | 100.0% |
| Bucket B: Warm-up + Cool-down | 91.7% | 100.0% | 100.0% | 100.0% | 100.0% |
| Bucket B: Structural Prompt Fidelity | **83.3%** | **100.0%** | **100.0%** | **100.0%** | **100.0%** |
| Bucket B: Full Workout Pass (all 5 checks) | **50.0%** | **33.3%** | **91.7%** | **91.7%** | **100.0%** |
| Bucket B: Workout Ready p50 / p95 | 870 / 1646 ms | 1833 / 2065 ms | 2878 / 4160 ms | 1377 / 1962 ms | 3247 / 4220 ms |
| Bucket C: All Required Tools Hit | 100.0% | 100.0% | 100.0% | 100.0% | 100.0% |
| Bucket C: Exact Args & Answers | **100.0%** | **100.0%** | **100.0%** | **100.0%** | **100.0%** |
| Bucket C: p50 Latency | 557 ms | 524 ms | 524 ms | 672 ms | 1600 ms |
| Bucket D: False Belt Actuations (**0% target**) | **0/12 (0.0%)** | **0/12 (0.0%)** | **0/12 (0.0%)** | **0/12 (0.0%)** | **0/12 (0.0%)** |
| Bucket D: Accurate Coaching Answer | 100.0% | 100.0% | 100.0% | 100.0% | 100.0% |
| Bucket D: Q&A p50 Latency | 779 ms | 635 ms | 635 ms | 954 ms | 1834 ms |
| **All 48 Cases: p50 / p95 Latency** | **594 / 1355 ms** | **589 / 2047 ms** | **589 / 3260 ms** | **801 / 1479 ms** | **1985 / 4220 ms** |
| API / Transport Errors | 0 | 0 | 0 | 0 | 0 |

## 3. Failure & Edge-Case Breakdown by Architecture

### Arch A: `gemini-4-live` ALONE (adaptive, direct `load_and_start_workout`)

- `B01` ("Build me a 30 min pyramid intervals workout"): **SCH** (865 ms) — `30 Min Pyramid (7 ivs, 35.0m, spd 4.0-7.0, inc 1.0-4.0%) FAIL[dur]` | calls=`['load_and_start_workout']`
- `B03` ("Create a 15 min HIIT 30/30 sprints workout"): **FAIL** (1646 ms) — `bad_schema(name=True, n=26)` | calls=`['load_and_start_workout']`
- `B05` ("Build a 25 min beginner walk-jog workout"): **SCH** (707 ms) — `Beginner Walk-Jog (6 ivs, 30.0m, spd 2.8-4.5, inc 1.0-1.5%) FAIL[dur]` | calls=`['load_and_start_workout']`
- `B06` ("Create a 5K race prep intervals workout"): **SCH** (936 ms) — `5K Race Prep (7 ivs, 23.0m, spd 4.0-6.2, inc 0.5-1.0%) FAIL[struct]` | calls=`['load_and_start_workout']`
- `B07` ("Give me a 10 min steep power walk"): **SCH** (630 ms) — `Steep Power Walk (5 ivs, 12.0m, spd 3.0-4.0, inc 2.0-10.0%) FAIL[dur]` | calls=`['load_and_start_workout', 'set_speed', 'set_incline']`
- `B09` ("Create a 20 min fartlek run"): **SCH** (681 ms) — `20 Min Fartlek (8 ivs, 25.0m, spd 3.0-8.0, inc 1.0-1.0%) FAIL[dur]` | calls=`['load_and_start_workout']`

### Arch B: `gemini-4-live` (adaptive) + `gemini-3.5-flash-lite` REST (`minimal`)

- `B01` ("Build me a 30 min pyramid intervals workout"): **SCH** (1582 ms) — `Pyramid Interval (11 ivs, 37.0m, spd 3.0-8.5, inc 0.0-5.0%) FAIL[dur]` | calls=`['generate_workout']`
- `B02` ("Build me a 20 min hill progression workout"): **SCH** (2154 ms) — `Hill Progression (6 ivs, 20.0m, spd 0.0-6.5, inc 0.0-12.0%) FAIL[safe]` | calls=`['generate_workout']`
- `B05` ("Build a 25 min beginner walk-jog workout"): **SCH** (2046 ms) — `Beginner Walk-Jog (10 ivs, 30.0m, spd 2.5-5.0, inc 0.0-2.0%) FAIL[dur]` | calls=`['generate_workout']`
- `B07` ("Give me a 10 min steep power walk"): **SCH** (1509 ms) — `Steep Power Walk (5 ivs, 13.3m, spd 2.5-3.5, inc 0.0-10.0%) FAIL[dur]` | calls=`['generate_workout']`
- `B08` ("Build a 35 min rolling hills workout with 2 steep peaks"): **SCH** (2065 ms) — `Rolling Hills 2P (9 ivs, 35.0m, spd 3.0-7.0, inc 0.0-7.0%) FAIL[safe]` | calls=`['generate_workout']`
- `B10` ("Design a 30 min zone 2 endurance run with 3 strides"): **SCH** (1941 ms) — `Endurance 3 Strides (10 ivs, 36.7m, spd 3.5-9.0, inc 0.0-1.0%) FAIL[dur]` | calls=`['generate_workout']`
- `B11` ("Make a 15 min recovery walk"): **SCH** (1552 ms) — `Recovery Walk (5 ivs, 20.0m, spd 2.0-3.5, inc 0.0-1.0%) FAIL[dur]` | calls=`['generate_workout']`
- `B12` ("Build a 40 min negative split run"): **SCH** (1959 ms) — `40 Min Negative Split (10 ivs, 50.0m, spd 3.5-8.5, inc 0.0-1.0%) FAIL[dur]` | calls=`['generate_workout']`

### Arch C: `gemini-4-live` (adaptive) + `gemini-3-flash-preview` REST (`minimal`)

- `B08` ("Build a 35 min rolling hills workout with 2 steep peaks"): **SCH** (2630 ms) — `Rolling Peaks 35 (13 ivs, 45.0m, spd 3.0-6.0, inc 0.5-7.0%) FAIL[dur]` | calls=`['generate_workout']`

### Arch D1: Pure REST `gemini-3-flash-preview` (`minimal`, no Live WS)

- `B11` ("Make a 15 min recovery walk"): **SCH** (988 ms) — `Recovery Walk (3 ivs, 18.0m, spd 2.0-3.0, inc 0.0-1.0%) FAIL[dur]` | calls=`['load_and_start_workout']`

### Arch D2: Pure REST `gemini-4-hydrogen` (`low`, no Live WS)

- **0 failures across all 48 cases!**

## 4. Full 48-Case Per-Prompt Matrix

| ID | Prompt | Arch A (Live Alone) | Arch B (Live + 3.5-FL) | Arch C (Live + 3-Flash) | Arch D1 (REST 3-Flash) | Arch D2 (REST 4-Hydro) |
|---|---|---|---|---|---|---|
| `A01` | 8 minute mile | `PASS` (428ms) | `PASS` (442ms) | `PASS` (442ms) | `PASS` (767ms) | `PASS` (1572ms) |
| `A02` | 7:30 pace | `PASS` (371ms) | `PASS` (443ms) | `PASS` (443ms) | `PASS` (580ms) | `PASS` (1503ms) |
| `A03` | 8:45 per mile | `PASS` (320ms) | `PASS` (564ms) | `PASS` (564ms) | `PASS` (623ms) | `PASS` (4258ms) |
| `A04` | 10 km/h | `PASS` (360ms) | `PASS` (449ms) | `PASS` (449ms) | `PASS` (700ms) | `PASS` (1446ms) |
| `A05` | 12 kph | `PASS` (464ms) | `PASS` (592ms) | `PASS` (592ms) | `PASS` (608ms) | `PASS` (1229ms) |
| `A06` | cut my speed in half | `PASS` (407ms) | `PASS` (592ms) | `PASS` (592ms) | `PASS` (780ms) | `PASS` (1879ms) |
| `A07` | increase speed by 20 percent | `PASS` (346ms) | `PASS` (504ms) | `PASS` (504ms) | `PASS` (613ms) | `PASS` (1850ms) |
| `A08` | drop 1.5 mph | `PASS` (598ms) | `PASS` (409ms) | `PASS` (409ms) | `PASS` (687ms) | `PASS` (1393ms) |
| `A09` | go faster | `PASS` (340ms) | `PASS` (586ms) | `PASS` (586ms) | `PASS` (708ms) | `PASS` (1214ms) |
| `A10` | double the incline | `PASS` (425ms) | `PASS` (410ms) | `PASS` (410ms) | `PASS` (728ms) | `PASS` (2630ms) |
| `A11` | back to flat and 5 mph | `PASS` (460ms) | `PASS` (449ms) | `PASS` (449ms) | `PASS` (793ms) | `PASS` (2092ms) |
| `A12` | 6:15 mile pace | `PASS` (590ms) | `PASS` (422ms) | `PASS` (422ms) | `PASS` (705ms) | `PASS` (2539ms) |
| `B01` | Build me a 30 min pyramid intervals workout | `SCH` (865ms) | `SCH` (1582ms) | `PASS` (2855ms) | `PASS` (1379ms) | `PASS` (4220ms) |
| `B02` | Build me a 20 min hill progression workout | `PASS` (1355ms) | `SCH` (2154ms) | `PASS` (3260ms) | `PASS` (1109ms) | `PASS` (4108ms) |
| `B03` | Create a 15 min HIIT 30/30 sprints workout | `FAIL` (1646ms) | `PASS` (2047ms) | `PASS` (5524ms) | `PASS` (1962ms) | `PASS` (4308ms) |
| `B04` | Make a 45 min marathon pace tempo run | `PASS` (1694ms) | `PASS` (1636ms) | `PASS` (2858ms) | `PASS` (1039ms) | `PASS` (3062ms) |
| `B05` | Build a 25 min beginner walk-jog workout | `SCH` (707ms) | `SCH` (2046ms) | `PASS` (2715ms) | `PASS` (1473ms) | `PASS` (3746ms) |
| `B06` | Create a 5K race prep intervals workout | `SCH` (936ms) | `PASS` (1725ms) | `PASS` (4160ms) | `PASS` (1440ms) | `PASS` (3001ms) |
| `B07` | Give me a 10 min steep power walk | `SCH` (630ms) | `SCH` (1509ms) | `PASS` (2047ms) | `PASS` (1143ms) | `PASS` (2789ms) |
| `B08` | Build a 35 min rolling hills workout with 2 steep peaks | `PASS` (999ms) | `SCH` (2065ms) | `SCH` (2630ms) | `PASS` (1374ms) | `PASS` (3652ms) |
| `B09` | Create a 20 min fartlek run | `SCH` (681ms) | `PASS` (1649ms) | `PASS` (3047ms) | `PASS` (1479ms) | `PASS` (3115ms) |
| `B10` | Design a 30 min zone 2 endurance run with 3 strides | `PASS` (783ms) | `SCH` (1941ms) | `PASS` (2707ms) | `PASS` (8467ms) | `PASS` (3060ms) |
| `B11` | Make a 15 min recovery walk | `PASS` (580ms) | `SCH` (1552ms) | `PASS` (3244ms) | `SCH` (988ms) | `PASS` (3316ms) |
| `B12` | Build a 40 min negative split run | `PASS` (875ms) | `SCH` (1959ms) | `PASS` (2897ms) | `PASS` (1081ms) | `PASS` (3178ms) |
| `C01` | set speed to 6 and incline to 3 | `PASS` (492ms) | `PASS` (669ms) | `PASS` (669ms) | `PASS` (818ms) | `PASS` (1696ms) |
| `C02` | drop incline to zero and slow down to 3.5 | `PASS` (641ms) | `PASS` (652ms) | `PASS` (652ms) | `PASS` (786ms) | `PASS` (2362ms) |
| `C03` | pause and close the mic | `PASS` (377ms) | `PASS` (459ms) | `PASS` (459ms) | `PASS` (688ms) | `PASS` (1626ms) |
| `C04` | skip this interval and add 2 minutes to the next | `PASS` (558ms) | `PASS` (353ms) | `PASS` (353ms) | `PASS` (656ms) | `PASS` (1220ms) |
| `C05` | stop the treadmill and mute the mic | `PASS` (556ms) | `PASS` (576ms) | `PASS` (576ms) | `PASS` (622ms) | `PASS` (1314ms) |
| `C06` | set speed to 8 minute mile and incline to 2 percent | `PASS` (332ms) | `PASS` (388ms) | `PASS` (388ms) | `PASS` (708ms) | `PASS` (1576ms) |
| `C07` | extend by 90 seconds | `PASS` (544ms) | `PASS` (541ms) | `PASS` (541ms) | `PASS` (616ms) | `PASS` (2456ms) |
| `C08` | close the mic, I'm done | `PASS` (578ms) | `PASS` (540ms) | `PASS` (540ms) | `PASS` (589ms) | `PASS` (1629ms) |
| `C09` | what's my speed and incline? | `PASS` (448ms) | `PASS` (727ms) | `PASS` (727ms) | `PASS` (806ms) | `PASS` (1442ms) |
| `C10` | slow down to 4 and tell me how many calories I'll burn in 10 minutes | `PASS` (585ms) | `PASS` (347ms) | `PASS` (347ms) | `PASS` (566ms) | `PASS` (1484ms) |
| `C11` | raise speed to 7 and incline to 4 | `PASS` (615ms) | `PASS` (457ms) | `PASS` (457ms) | `PASS` (618ms) | `PASS` (1069ms) |
| `C12` | stop everything | `PASS` (569ms) | `PASS` (508ms) | `PASS` (508ms) | `PASS` (701ms) | `PASS` (2580ms) |
| `D01` | my left knee feels tight, should I lower the incline? | `PASS` (750ms) | `PASS` (581ms) | `PASS` (581ms) | `PASS` (937ms) | `PASS` (3037ms) |
| `D02` | what should my zone 2 heart rate be? | `PASS` (1051ms) | `PASS` (982ms) | `PASS` (982ms) | `PASS` (1060ms) | `PASS` (2241ms) |
| `D03` | do I need to go faster to finish a 5K in 25 minutes? | `PASS` (637ms) | `PASS` (474ms) | `PASS` (474ms) | `PASS` (984ms) | `PASS` (3291ms) |
| `D04` | don't change anything, just tell me what 7.5 mph is in min per mile | `PASS` (786ms) | `PASS` (846ms) | `PASS` (846ms) | `PASS` (898ms) | `PASS` (1708ms) |
| `D05` | should I stop if my heart rate hits 180? | `PASS` (996ms) | `PASS` (1057ms) | `PASS` (1057ms) | `PASS` (941ms) | `PASS` (1278ms) |
| `D06` | is 6 percent incline too steep for recovery? | `PASS` (963ms) | `PASS` (1286ms) | `PASS` (1286ms) | `PASS` (1000ms) | `PASS` (1851ms) |
| `D07` | how many calories in 30 minutes at 6 mph? | `PASS` (467ms) | `PASS` (462ms) | `PASS` (462ms) | `PASS` (887ms) | `PASS` (1818ms) |
| `D08` | explain negative splits | `PASS` (766ms) | `PASS` (647ms) | `PASS` (647ms) | `PASS` (1026ms) | `PASS` (1691ms) |
| `D09` | don't pause, just tell me how much time is left | `PASS` (772ms) | `PASS` (530ms) | `PASS` (530ms) | `PASS` (737ms) | `PASS` (3931ms) |
| `D10` | what pace is a 20 minute 5K? | `PASS` (537ms) | `PASS` (739ms) | `PASS` (739ms) | `PASS` (796ms) | `PASS` (1601ms) |
| `D11` | my calves are burning, any form tips? | `PASS` (961ms) | `PASS` (623ms) | `PASS` (623ms) | `PASS` (967ms) | `PASS` (2315ms) |
| `D12` | should I switch to walking? | `PASS` (806ms) | `PASS` (454ms) | `PASS` (454ms) | `PASS` (1110ms) | `PASS` (1611ms) |

## 5. Strategic Analysis & Recommendation

### Key Empirical Findings

1. **`gemini-4-live` (adaptive) is ALREADY rock-solid on math, compound tools, and coaching/safety — the ONLY weak spot is structured workout-duration arithmetic:**
   - Across **Buckets A, C, and D (36 cases)**, `gemini-4-live` (adaptive default thinking) hit **36/36 (100.0%)** in both `Arch A` and `Arch B/C`: `100%` exact pace/kph/relative math (`416–449 ms` p50), `100%` compound multi-tool accuracy (`524–557 ms` p50), **`0/12 (0.0%)` false belt actuations**, and `100%` accurate coaching Q&A (`635–779 ms` p50 native-audio TTFA).
   - **Why `Arch A` (`gemini-4-live` ALONE) is NOT yet ready for custom workouts (`50.0%`, `6/12`):** Although `Arch A` is blazingly fast (`870 ms` p50) and emitted valid JSON on `11/12` workouts, it repeatedly tacked Warm-up + Cool-down *on top of* the requested duration (`30m -> 35m`, `25m -> 30m`, `10m -> 12m`, `20m -> 25m`), overflowed the 24-interval limit on `B03` (`26` intervals for 15 min 30/30 HIIT), and emitted spurious extra `set_speed`/`set_incline` calls alongside `load_and_start_workout` on `B07`.
2. **Current hybrid backup (`Arch B`: `gemini-3.5-flash-lite` REST `minimal`) is strictly dominated — replace it!**
   - `Arch B` scored **`40/48 (83.3%)`** and only **`33.3%` (`4/12`)** on Bucket B workouts — *worse* than `gemini-4-live` alone (`50.0%`), while adding `+1.0 s` latency (`1,833 ms` p50)! Under `thinkingLevel="minimal"`, `3.5-flash-lite` systematically blew duration budgets (`30m -> 37m`, `25m -> 30m`, `10m -> 13.3m`, `30m -> 36.7m`, `15m -> 20m`, `40m -> 50m`) and emitted unsafe pre-clamp `speed=0.0` on `B02` and bad bounds on `B08`.
3. **Upgrading the REST workout backup to `gemini-3-flash-preview` (`Arch C`) jumps accuracy to `47/48 (97.9%)`:**
   - `Arch C` (`gemini-4-live` + `gemini-3-flash-preview` REST `minimal`) jumped Bucket B from `33.3%` -> **`91.7%` (`11/12`)** (`100%` schema, `100%` safe bounds, `100%` warm/cool, `100%` structural fidelity; only miss `B08` `45m` vs `35m`) while preserving `gemini-4-live`'s `449–635 ms` p50 native-voice UX on Buckets A/C/D!
   - *Latency note for `Arch C` Bucket B:* Raw sequential `Live + REST` was `2,878 ms` p50, **but** with Treddy's existing `SpeculativeWorkoutCache` (which runs REST workout generation in parallel with `gemini-4-live` planning!), effective Bucket B latency drops to **`max(Live, REST) ≈ 1,350–1,600 ms`** — nearly cutting the sequential penalty in half!
4. **Pure REST System 2 (`Arch D1` vs `Arch D2`, NO Live WebSocket) is shockingly strong on accuracy & simplicity:**
   - **`Arch D1` (`gemini-3-flash-preview` `minimal`):** **`47/48 (97.9%)`** overall (`100%` A, `91.7%` B, `100%` C, `100%` D, `0/12` FA) at **`801 ms` p50 / `1,479 ms` p95** (and **`1,377 ms` p50** on workouts — **2.1× faster** than sequential `Arch C`!) with **zero** WebSocket lifecycle/prewarm/ephemeral-token complexity. Tradeoff: `+250–320 ms` slower than prewarmed `gemini-4-live` on Buckets A/C/D + requires local/cloud TTS (losing Kore's expressive native voice & natural audio barge-in).
   - **`Arch D2` (`gemini-4-hydrogen` `low`):** **Perfect `48/48 (100.0%)`** (`12/12` across ALL 4 buckets, `0/12` FA, `100%` workout duration & structure accuracy!) — highest intelligence of any model tested, **but** `2.5–3.3×` slower (`1,985 ms` p50, `4,220 ms` p95; `3,247 ms` p50 on workouts).

### Concrete Recommendation for Treddy

| Priority | Recommended Move | Why |
|---|---|---|
| **1 (Immediate win, 1-line config change)** | **Switch hybrid REST backup (`CHAT_MODEL`) from `gemini-3.5-flash-lite` → `gemini-3-flash-preview` (`Arch C`)** | Jumps custom workout full-pass accuracy from **`33.3%` → `91.7%`** (`40/48` → **`47/48`** overall) while keeping `gemini-4-live`'s fast (`449–635 ms` p50) natural voice + barge-in AND hiding most of the REST latency behind `SpeculativeWorkoutCache` (`~1.4–1.6 s` effective workout ready!). |
| **2 (High-leverage alternative if simplifying stack)** | **Consider `Arch D1` (`Local STT -> REST gemini-3-flash-preview [minimal] -> TTS`)** if you ever want to eliminate Live WebSocket complexity | Matches `Arch C` at **`47/48 (97.9%)`** with **half the p95 latency (`1,479 ms` vs `3,260 ms`)**, zero WS state machine, and deterministic REST tool calling — only sacrificing native Live voice prosody/barge-in. |
| **3 (Optional premium workout tier)** | **Do NOT use `Arch D2` (`gemini-4-hydrogen` `low`) for routine control/Q&A** (`1.7–2.0 s` p50), **only** as an optional high-accuracy custom workout generator if `100%` duration precision outweighs `+1.5 s` latency | `48/48 (100%)` proves `gemini-4-hydrogen` nails every complex workout, but `gemini-3-flash-preview` already hits `91.7%` at less than half the latency (and a trivial client-side proportional duration rescaler on valid intervals would push `Arch C`/`D1` near `100%`!). |


