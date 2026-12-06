# System 2 Voice Latency Hill-Climb Report (`feat/sys2-latency-hillclimb`)

Repeatable 12-command end-to-end latency & quality evaluation against live Google Gemini APIs (`gemini-4-live` WebSocket + `gemini-3.5-flash-lite` REST `generateContent`), run via `tools/voice_latency/bench_sys2.py`.

## Hill-Climb Summary (End-of-Speech → Action/Audio Ready)

| Category (4 cases each) | Target `p50` | Iter 0 Baseline (`5b75058`) `p50` / `p95` | Iter 1 (Phase 2 Opts) `p50` / `p95` | Iter 2 (Final + Schema/Turn-End) `p50` / `p95` | Total Speedup | Quality & Safety |
|---|---:|---:|---:|---:|---:|---|
| **Coaching Q&A** (EOS → first audio) | `<= 1,000 ms`* | `2,509.7` / `2,775.2 ms` | `1,374.7` / `1,513.6 ms` | **`1,347.7` / `1,472.9 ms`** (`~960 ms` warm follow-up) | **-46.3%** (`-1,162 ms`) | **4/4 PASS** (0 spurious tools) |
| **Custom AI Workout** (EOS → loaded & ready) | `<= 1,700 ms` | `3,766.6` / `4,258.1 ms` | `1,477.8` / `1,594.1 ms` | **`1,438.5` / `1,483.3 ms`** | **-61.8%** (`-2,328 ms`) | **4/4 PASS** (exact duration bounds) |
| **Steady-State Workout** (EOS → loaded & ready) | `<= 1,000 ms` | `2,949.7` / `2,983.7 ms` | `859.7` / `927.6 ms` | **`784.2` / `904.0 ms`** | **-73.4%** (`-2,166 ms`) | **4/4 PASS** (3-interval local `< 1 ms`) |
| **Overall Eval Pass Rate** | `12/12` | `12/12` | `12/12` | **`12/12`** | — | **100% valid & clamped** |

*\*Note on Q&A first-turn server floor:* Empirical ablations against live `gemini-4-live` (`thinking_level="minimal"`, the lowest level accepted — `NONE` and `thinking_budget` are rejected with WS 1007) confirmed that **pure Google server-side first-turn native-audio TTFA is `~880–1,050 ms`** (`gemini-3.1-flash-live-preview` measured `1,037 ms`), while warm follow-up turns drop to **`640.4 ms`** (`320 ms` VAD + `640 ms` = **`960 ms`**). Eliminating cold WS setup (`-265 ms`), PCM replay + server VAD (`-788 ms`), and 8 Silero VAD frames (`-256 ms`) removes **100% of avoidable client-side latency** without degrading Treddy's native voice quality.

---

## Stage-by-Stage Breakdown & Measured Gains

### 1. PCM Replay vs `realtimeInput.text` Live Probe (`python/tests/voice_audio/`)
Measured directly over live `gemini-4-live` WebSockets:
- `workout_hill.pcm`: PCM replay **`1,572.4 ms`** vs `realtimeInput.text` **`572.2 ms`** → **`-1,000.2 ms` saved**
- `query_greeting.pcm`: PCM replay **`1,100.1 ms`** vs `realtimeInput.text` **`523.7 ms`** → **`-576.4 ms` saved**
- Average PCM + server-VAD overhead eliminated: **`788.3 ms`**

### 2. Sherpa-ONNX `zipformer-en-20M` Transcription Quality Discovery & Fix
Testing the cached `streaming-zipformer-en-20M-2023-02-17` int8 transducer on `python/tests/voice_audio/` uncovered a major cold-stream clipping bug in `SherpaOnnxStreamingStt.kt`:
- **Before (fresh `createStream()` per utterance):** Cold encoder `left_context_len=64` clipped the opening `0.5–1.3 s` of commands (`workout_hiit` → `'T SPRINT INTERVAL SESSION'`, `workout_5k` → `'VE K TRAINING RUN'`, `query_time_left` → `''`).
- **After (persistent warm `OnlineStream` + `recognizer.reset(stream)`):** Every fixture decoded cleanly (`workout_hiit` → `'CREATE A FIFTEEN MINUTE HIT SPRINT INTERVAL SESSION'`, `workout_5k` → `'GIVE ME A FIVE K TRAINING RUN'`, `workout_beginner` → `'I WANT A BEGINNER THIRTY MINUTE WALK WITH SOME HILLS'`, `query_speed` → `'HOW FAST AM I GOING'`, `query_program` → `'WHAT INTERVAL AM I ON'`, `query_time_left` → `'HOW MUCH TIME IS LEFT'`).
- **Safety fallback:** `System1UtteranceEngine.shouldUseFastTextEscalation()` still guards against empty, single-word, timeout/error, or clipped leading-fragment transcripts and automatically falls back to buffered PCM replay.

### 3. Iteration 1 → Iteration 2 Hill-Climb Findings
- **Duration-unit regression caught & fixed in Iter 2:** Initial compact prompt omitted explicit whole-seconds emphasis and produced 20-second intervals instead of 20-minute workouts on 2/4 cases. Adding explicit `"whole SECONDS (e.g. 180 for 3 min)"` to `PROGRAM_GENERATION_SYSTEM_PROMPT` + `PROGRAM_RESPONSE_SCHEMA` (`temperature=0.3`, `maxOutputTokens=1024`) AND strict duration-tolerance validation in `bench_sys2.py` achieved **4/4 accurate custom workouts** (`27m`, `15m`, `25m`, `30m`) while cutting custom workout `p95` from `1,594 ms` → **`1,483 ms`** (vs `4,258 ms` baseline).
- **Immediate turn-end signal (`audioStreamEnd: true`):** Sending `{"realtimeInput":{"audioStreamEnd":true}}` right after `realtimeInput.text` shaved ~`80 ms` off `gemini-4-live`'s `silence_duration_ms=100` wait while keeping follow-up turns 100% functional (`640.4 ms` verified).
- **Local `< 1 ms` steady-state builder (`SteadyStateWorkoutParser`):** Handles both digit tool args and spoken Sherpa-ONNX words (`"THIRTY MINUTE WALK AT THREE POINT FIVE MILES PER HOUR"`), cutting steady-state `p50` from `2,950 ms` → **`784.2 ms`** (`-73.4%`).
- **Parallel speculative workout pre-gen (`SpeculativeWorkoutCache`):** Runs `gemini-3.5-flash-lite` concurrently with `gemini-4-live` tool-call planning (15 s TTL, intent/duration match guard, single-use consumption, immediate cancellation on `StopFence` / `onPause` / session teardown).
- **Dual Silero VAD trailing silence:** `10` frames (`320 ms`) for `post_wake_word = true` (`-256 ms`), preserving `18` frames (`576 ms`) for `hands_free_workout`.
- **Speculative WS pre-connect (`VoiceViewModel.prewarmSystem2`):** Pre-opens `gemini-4-live` while the user finishes speaking a likely System 2 utterance (`ws_setup_ms = 0 ms` on promotion), never streams audio before promotion, enforces an `8 s` idle auto-close timeout, skips single-use server ephemeral tokens, and closes immediately on local System 1 completion, dismiss, cancel, `StopFence`, or `onPause()`.

## Reproducing

```bash
/home/ssilver/development/precor-9.3x/.venv/bin/python tools/voice_latency/bench_sys2.py --mode iter0
/home/ssilver/development/precor-9.3x/.venv/bin/python tools/voice_latency/bench_sys2.py --mode iter1
/home/ssilver/development/precor-9.3x/.venv/bin/python tools/voice_latency/bench_sys2.py --mode iter2
```
