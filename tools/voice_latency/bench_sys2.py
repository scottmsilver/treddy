#!/usr/bin/env python3
"""Repeatable System 2 (Gemini Live + Workout Gen) Latency & Quality Benchmark.

Measures real end-to-end latency and output validity across 12 realistic
escalated commands (4 coaching Q&As, 4 custom AI workouts, 4 steady-state
workouts) plus real PCM-vs-text escalation comparison on cached audio fixtures.

Reads `.gemini_key` (or GEMINI_API_KEY env var) safely without ever printing it.

Usage:
    /home/ssilver/development/precor-9.3x/.venv/bin/python tools/voice_latency/bench_sys2.py --mode iter0
    /home/ssilver/development/precor-9.3x/.venv/bin/python tools/voice_latency/bench_sys2.py --mode iter1
    /home/ssilver/development/precor-9.3x/.venv/bin/python tools/voice_latency/bench_sys2.py --mode iter2
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import logging
import math
import os
import re
import statistics
import struct
import sys
import time
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any

import requests
import websockets

# Never allow websockets DEBUG logging to emit handshake URLs containing ?key=...
logging.getLogger("websockets").setLevel(logging.WARNING)
logging.getLogger("websockets.client").setLevel(logging.WARNING)
logging.getLogger("websockets.protocol").setLevel(logging.WARNING)

LIVE_MODEL_DEFAULT = "gemini-4-live"
CHAT_MODEL_DEFAULT = "gemini-3.5-flash-lite"
WS_BASE = (
    "wss://generativelanguage.googleapis.com/ws/"
    "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
)
REST_BASE = "https://generativelanguage.googleapis.com/v1beta/models"

# Mirrors kotlin/app/.../voice/VoiceTools.kt
VOICE_SYSTEM_PROMPT = """You are Treddy. If asked your name, say it is Treddy.
You are an AI treadmill coach. Your personality is lightly jokey and cynical, but always kind.
Be brief, friendly, motivating. Respond in 1-3 short sentences max.
Feel free to use emoji in your text responses when it feels natural.

Tools:
- set_speed: change speed (mph). Use 0 to stop belt.
- set_incline: change incline (0-15%)
- start_workout: create & start an interval program from a description
- stop_treadmill: emergency stop (speed 0, incline 0, end program)
- pause_program / resume_program: pause/resume interval programs
- skip_interval: skip to next interval
- extend_interval: add or subtract seconds from current interval (positive = longer, negative = shorter)
- add_time: add extra intervals at the end of the current program

CRITICAL RULE — never change speed, incline, or any treadmill setting unless the user explicitly asks you to. Do NOT proactively adjust settings to "push" or "challenge" the user. Only use tools in direct response to a clear user request.

Guidelines:
- For workout requests, use start_workout with a detailed description
- For simple adjustments ("faster", "more incline"), use set_speed/set_incline
- Walking: 2-4 mph. Jogging: 4-6 mph. Running: 6+ mph
- If user says "stop", use stop_treadmill immediately
- For "more time", "extend", "add 5 minutes" etc., use extend_interval or add_time
- extend_interval changes the CURRENT interval's duration (e.g. +60 adds 1 min)
- add_time appends new intervals at the END of the program
- Always confirm what you did briefly
"""

TOOL_DECLARATIONS = [
    {
        "name": "set_speed",
        "description": "Set treadmill belt speed",
        "parameters": {
            "type": "OBJECT",
            "properties": {"mph": {"type": "NUMBER", "description": "Speed in mph (0-12)"}},
            "required": ["mph"],
        },
    },
    {
        "name": "set_incline",
        "description": "Set treadmill incline grade",
        "parameters": {
            "type": "OBJECT",
            "properties": {"incline": {"type": "NUMBER", "description": "Incline percent (0-15)"}},
            "required": ["incline"],
        },
    },
    {
        "name": "start_workout",
        "description": "Generate and start an interval training program",
        "parameters": {
            "type": "OBJECT",
            "properties": {"description": {"type": "STRING", "description": "Workout description"}},
            "required": ["description"],
        },
    },
    {
        "name": "stop_treadmill",
        "description": "Stop the treadmill and end any running program",
        "parameters": {"type": "OBJECT", "properties": {}},
    },
    {
        "name": "pause_program",
        "description": "Pause the running interval program",
        "parameters": {"type": "OBJECT", "properties": {}},
    },
    {
        "name": "resume_program",
        "description": "Resume a paused program",
        "parameters": {"type": "OBJECT", "properties": {}},
    },
    {
        "name": "skip_interval",
        "description": "Skip to next interval in program",
        "parameters": {"type": "OBJECT", "properties": {}},
    },
    {
        "name": "extend_interval",
        "description": "Add or subtract seconds from the current interval duration.",
        "parameters": {
            "type": "OBJECT",
            "properties": {"seconds": {"type": "NUMBER", "description": "Seconds to add or subtract"}},
            "required": ["seconds"],
        },
    },
]

# Mirrors GeminiDirectClient.kt PROGRAM_GENERATION_SYSTEM_PROMPT (Iter 0 / Iter 1)
PROGRAM_PROMPT_V0 = (
    "You design treadmill interval workouts. Reply with ONE JSON object and nothing else.\n"
    'Schema: {"name": "<short title>", "intervals": [{"name": "<label under 16 chars>", '
    '"duration": <whole seconds >= 10>, "speed": <mph 0.5 to 12.0>, '
    '"incline": <percent 0.0 to 15.0 in 0.5 steps>}]}\n'
    "Use at most 24 intervals. Always begin with a warm-up interval and end with a cool-down interval.\n"
    "Walking: 2.0-4.0 mph. Jogging: 4.0-6.0 mph. Running: 6.0-12.0 mph.\n"
    "Emit valid JSON only — no prose, no code fences, no trailing text."
)

# Compact high-speed workout generation prompt + strict responseSchema (Iter 2+)
# Mirrors GeminiDirectClient.kt PROGRAM_GENERATION_SYSTEM_PROMPT + PROGRAM_RESPONSE_SCHEMA
PROGRAM_PROMPT_V2 = (
    "Design a concise treadmill interval workout JSON matching the schema. "
    "CRITICAL: every interval duration MUST be in whole SECONDS (e.g. 180 for 3 min, 300 for 5 min) "
    "and the sum of interval durations MUST equal the requested workout duration in seconds. "
    "Use 5-9 intervals (at most 24, start with Warm-up, end with Cool-down). "
    "Speed 0.5-12.0 mph (walk 2.0-4.0, jog 4.0-6.0, run 6.0-12.0). "
    "Incline 0.0-15.0 in 0.5 steps. Interval name <= 16 chars. "
    "Emit valid JSON only — no prose or code fences."
)

PROGRAM_RESPONSE_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "name": {"type": "STRING"},
        "intervals": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "name": {"type": "STRING"},
                    "duration": {
                        "type": "INTEGER",
                        "description": "Duration in whole SECONDS (e.g. 180 for 3 min)",
                    },
                    "speed": {"type": "NUMBER"},
                    "incline": {"type": "NUMBER"},
                },
                "required": ["name", "duration", "speed", "incline"],
            },
        },
    },
    "required": ["name", "intervals"],
}

EVAL_CASES = [
    # 4 Coaching Q&As
    {
        "id": "qa_cadence",
        "category": "qa",
        "prompt": "What cadence should I aim for when running a 10K on the treadmill?",
    },
    {
        "id": "qa_zone2",
        "category": "qa",
        "prompt": "How do I know if I am staying in Zone 2 heart rate during an easy jog?",
    },
    {
        "id": "qa_incline_road",
        "category": "qa",
        "prompt": "Should I set the treadmill incline to one percent to match outdoor road running?",
    },
    {
        "id": "qa_calves",
        "category": "qa",
        "prompt": "My calves get tight after ten minutes of hill walking, any quick form tips?",
    },
    # 4 Custom AI Workouts
    {
        "id": "custom_hill",
        "category": "custom_workout",
        "prompt": "Build me a 20 minute hill climb workout with progressive incline peaks",
        "expected_min": 20,
    },
    {
        "id": "custom_hiit",
        "category": "custom_workout",
        "prompt": "Create a 15 minute HIIT sprint interval session with recovery jogs",
        "expected_min": 15,
    },
    {
        "id": "custom_pyramid",
        "category": "custom_workout",
        "prompt": "Make a 25 minute speed pyramid workout peaking around 8 miles per hour",
        "expected_min": 25,
    },
    {
        "id": "custom_5k",
        "category": "custom_workout",
        "prompt": "Design a 30 minute 5K tempo run with warm up and cool down",
        "expected_min": 30,
    },
    # 4 Steady-State Workouts
    {
        "id": "steady_walk",
        "category": "steady_workout",
        "prompt": "Give me a 30 minute walk at 3.5 miles per hour",
        "expected_min": 30,
        "expected_speed": 3.5,
        "expected_incline": 0.0,
    },
    {
        "id": "steady_incline_walk",
        "category": "steady_workout",
        "prompt": "Start a 20 minute steady walk at 3 miles per hour and 6 percent incline",
        "expected_min": 20,
        "expected_speed": 3.0,
        "expected_incline": 6.0,
    },
    {
        "id": "steady_jog",
        "category": "steady_workout",
        "prompt": "Make a 25 minute steady run at 5.5 miles per hour",
        "expected_min": 25,
        "expected_speed": 5.5,
        "expected_incline": 0.0,
    },
    {
        "id": "steady_easy_flat",
        "category": "steady_workout",
        "prompt": "Build me a 15 minute easy jog at 4.5 mph at 1 percent incline",
        "expected_min": 15,
        "expected_speed": 4.5,
        "expected_incline": 1.0,
    },
]

# Local steady-state parser mirror (exact algorithm implemented in SteadyStateWorkoutParser.kt)
_COMPLEX_KEYWORDS = re.compile(
    r"\b(interval|intervals|pyramid|hill|hills|hiit|hit|sprint|sprints|tempo|progression|"
    r"progressive|fartlek|ladder|tabata|surge|surges|repeats|repeat|5k|10k|race|peaks|peak|"
    r"rolling|alternating|alternate|ramping|ramp|build\s+up|speed\s+play|vo2|threshold|"
    r"recovery|recoveries|then|after|followed\s+by|starting\s+at|start\s+at|finishing\s+at|"
    r"finish\s+at|ending\s+at|end\s+at|slow\s+to|slow\s+down|speed\s+up|increase|decrease|"
    r"switch|change|drop\s+to|bump\s+to|step\s+up|step\s+down|build\s+to|ramp\s+to|"
    r"cool\s+down\s+to|warm\s+up\s+at|for\s+the\s+last|for\s+the\s+first|halfway|"
    r"decline|downhill|negative|minus|between|varying|vary|varies)\b",
    re.IGNORECASE,
)
_NEGATIVE_NUM_RE = re.compile(r"(?<!\w)-\s*\d")
_RANGE_TRANSITION_RE = re.compile(
    r"\bfrom\s+\d+(?:\.\d+)?\b.*\bto\s+\d+(?:\.\d+)?\b"
    r"|\bevery\s+\d+(?:\.\d+)?\b"
    r"|\b\d+(?:\.\d+)?\s*(?:to|and|-)\s*\d+(?:\.\d+)?\s*(?:mph|miles?\s+per\s+hour|%|percent\b)",
    re.IGNORECASE,
)
_ADJ_HR_MIN_SEP_RE = re.compile(r"^\s*(?:,|and\s+)?$", re.IGNORECASE)
_DURATION_MIN_RE = re.compile(
    r"\b(\d+(?:\.\d+)?)\s*(?:-|\s)?\s*(?:minutes?|mins?|min)\b",
    re.IGNORECASE,
)
_DURATION_HR_RE = re.compile(
    r"\b(\d+(?:\.\d+)?)\s*(?:-|\s)?\s*(?:hours?|hrs?|hr)\b",
    re.IGNORECASE,
)
_SPEED_RE = re.compile(
    r"\b(\d+(?:\.\d+)?)\s*(?:mph|miles?\s+per\s+hour)\b",
    re.IGNORECASE,
)
_INCLINE_RE = re.compile(
    r"\b(?:incline|grade)\s+(?:of\s+|at\s+|to\s+)?(\d+(?:\.\d+)?)(?:\s*(?:%|percent\b))?"
    r"|\b(\d+(?:\.\d+)?)\s*(?:%|percent\b)(?:\s*(?:incline|grade)\b)?",
    re.IGNORECASE,
)


def try_build_local_steady_state(description: str) -> dict[str, Any] | None:
    if not description or _NEGATIVE_NUM_RE.search(description) or _COMPLEX_KEYWORDS.search(description):
        return None
    if _RANGE_TRANSITION_RE.search(description):
        return None
    norm = re.sub(r"(?<!\d)\.(\d+)", r"0.\1", description.lower())
    if _RANGE_TRANSITION_RE.search(norm):
        return None
    min_matches = list(_DURATION_MIN_RE.finditer(norm))
    hr_matches = list(_DURATION_HR_RE.finditer(norm))
    if len(min_matches) > 1 or len(hr_matches) > 1 or (not min_matches and not hr_matches):
        return None
    if len(hr_matches) == 1 and len(min_matches) == 1:
        if hr_matches[0].end() > min_matches[0].start():
            return None
        if not _ADJ_HR_MIN_SEP_RE.match(norm[hr_matches[0].end():min_matches[0].start()]):
            return None
    total_min = (
        (float(hr_matches[0].group(1)) * 60.0 if hr_matches else 0.0)
        + (float(min_matches[0].group(1)) if min_matches else 0.0)
    )
    spd_matches = _SPEED_RE.findall(norm)
    if len(spd_matches) != 1:
        return None
    raw_speed = float(spd_matches[0])
    if raw_speed < 0.5 or raw_speed > 12.0 or total_min < 2.0 or total_min > 120.0:
        return None
    speed = round(max(0.5, min(12.0, raw_speed)), 1)
    inc_matches = _INCLINE_RE.findall(norm)
    if len(inc_matches) > 1:
        return None
    raw_inc = float(inc_matches[0][0] or inc_matches[0][1]) if inc_matches else 0.0
    if raw_inc < 0.0 or raw_inc > 15.0:
        return None
    incline = round(max(0.0, min(15.0, raw_inc)) * 2.0) / 2.0

    total_sec = int(round(total_min * 60))
    if total_sec <= 180:
        intervals = [{"name": "Steady", "duration": total_sec, "speed": speed, "incline": incline}]
    else:
        warm_sec = min(180, max(60, int(round(total_sec * 0.10 / 30.0)) * 30))
        cool_sec = warm_sec
        main_sec = total_sec - warm_sec - cool_sec
        warm_speed = round(max(0.5, min(speed, speed * 0.72)), 1)
        cool_speed = round(max(0.5, min(speed, speed * 0.65)), 1)
        warm_inc = round(min(incline, max(0.0, incline * 0.5)) * 2.0) / 2.0
        intervals = [
            {"name": "Warm-up", "duration": warm_sec, "speed": warm_speed, "incline": warm_inc},
            {"name": "Steady Main", "duration": main_sec, "speed": speed, "incline": incline},
            {"name": "Cool-down", "duration": cool_sec, "speed": cool_speed, "incline": 0.0},
        ]
    inc_label = f" @ {incline:.1f}%" if incline > 0 else ""
    return {
        "name": f"{int(round(total_min))}m Steady {speed:.1f} mph{inc_label}"[:40],
        "intervals": intervals,
    }


def load_api_key() -> str:
    env_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if env_key:
        return env_key
    candidates = [
        Path.cwd() / ".gemini_key",
        Path(__file__).resolve().parents[2] / ".gemini_key",
        Path("/home/ssilver/development/precor-9.3x/.gemini_key"),
    ]
    for p in candidates:
        if p.is_file():
            key = p.read_text(encoding="utf-8").strip()
            if key:
                return key
    raise RuntimeError("Missing .gemini_key (checked cwd, repo root, and GEMINI_API_KEY)")


def validate_program(
    prog: dict[str, Any],
    expected_min: float | None = None,
    expected_speed: float | None = None,
    expected_incline: float | None = None,
    steady_state: bool = False,
) -> tuple[bool, str]:
    if not isinstance(prog, dict):
        return False, "not a dict"
    name = str(prog.get("name", "")).strip()
    ivs = prog.get("intervals")
    if not name or not isinstance(ivs, list) or not (1 <= len(ivs) <= 24):
        return False, f"invalid name/intervals count={len(ivs) if isinstance(ivs, list) else None}"
    total_sec = 0.0
    main_iv: dict[str, float] | None = None
    for i, iv in enumerate(ivs):
        try:
            d = float(iv["duration"])
            s = float(iv["speed"])
            inc = float(iv["incline"])
        except Exception:
            return False, f"missing numeric fields at interval {i}"
        if not (10 <= d <= 7200) or not (0.5 <= s <= 12.0) or not (0.0 <= inc <= 15.0):
            return False, f"out-of-bounds at interval {i}: d={d}, s={s}, inc={inc}"
        total_sec += d
        if main_iv is None or d > main_iv["duration"]:
            main_iv = {"duration": d, "speed": s, "incline": inc}
    total_min = total_sec / 60.0
    if expected_min is not None:
        if steady_state:
            if abs(total_min - expected_min) > 1.0:
                return False, f"steady duration mismatch: got {total_min:.1f}m vs expected {expected_min:.0f}m"
        elif not (expected_min * 0.65 <= total_min <= expected_min * 1.45):
            return False, f"duration mismatch: got {total_min:.1f}m vs expected {expected_min:.0f}m"
    if steady_state and main_iv is not None:
        if expected_speed is not None and abs(main_iv["speed"] - expected_speed) > 0.15:
            return False, f"steady speed mismatch: got {main_iv['speed']:.1f} vs expected {expected_speed:.1f} mph"
        if expected_incline is not None and abs(main_iv["incline"] - expected_incline) > 0.5:
            return False, f"steady incline mismatch: got {main_iv['incline']:.1f}% vs expected {expected_incline:.1f}%"
    return True, f"ok ({len(ivs)} ivs, {round(total_min)}m)"


def build_live_setup(model: str) -> dict[str, Any]:
    return {
        "setup": {
            "model": f"models/{model}",
            "system_instruction": {
                "parts": [
                    {
                        "text": VOICE_SYSTEM_PROMPT
                        + "\n\nCurrent treadmill state:\nSpeed: 0.0 mph\nIncline: 0.0%\nMode: proxy"
                    }
                ]
            },
            "tools": [{"function_declarations": TOOL_DECLARATIONS}],
            "generation_config": {
                "speech_config": {
                    "voice_config": {"prebuilt_voice_config": {"voice_name": "Kore"}}
                },
                "response_modalities": ["AUDIO"],
                "thinking_config": {"thinking_level": "minimal"},
            },
            "realtime_input_config": {
                "automatic_activity_detection": {
                    "end_of_speech_sensitivity": "END_SENSITIVITY_HIGH",
                    "silence_duration_ms": 100,
                }
            },
        }
    }


def rest_generate_workout(
    session: requests.Session,
    api_key: str,
    model: str,
    description: str,
    mode: str,
) -> tuple[dict[str, Any], float]:
    t0 = time.perf_counter()
    if mode == "iter2":
        sys_prompt = PROGRAM_PROMPT_V2
        gen_cfg: dict[str, Any] = {
            "temperature": 0.3,
            "maxOutputTokens": 1024,
            "responseMimeType": "application/json",
            "responseSchema": PROGRAM_RESPONSE_SCHEMA,
            "thinkingConfig": {"thinkingLevel": "minimal"},
        }
    else:
        sys_prompt = PROGRAM_PROMPT_V0
        gen_cfg = {
            "temperature": 0.7,
            "maxOutputTokens": 4096,
            "responseMimeType": "application/json",
            "thinkingConfig": {"thinkingLevel": "minimal"},
        }
    payload = {
        "system_instruction": {"parts": [{"text": sys_prompt}]},
        "contents": [{"role": "user", "parts": [{"text": description}]}],
        "generationConfig": gen_cfg,
    }
    url = f"{REST_BASE}/{model}:generateContent"
    resp = session.post(
        url,
        headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
        json=payload,
        timeout=30,
    )
    resp.raise_for_status()
    data = resp.json()
    parts = data["candidates"][0]["content"]["parts"]
    raw_text = "".join(p.get("text", "") for p in parts).strip()
    if raw_text.startswith("```"):
        raw_text = raw_text.split("\n", 1)[1].rsplit("```", 1)[0].strip()
    prog = json.loads(raw_text)
    # Clamp like GeminiDirectClient.parseAndClampProgram
    clamped_ivs = []
    for i, iv in enumerate(prog.get("intervals", [])[:24]):
        clamped_ivs.append({
            "name": (str(iv.get("name", f"Interval {i+1}")).strip() or f"Interval {i+1}")[:16],
            "duration": float(max(10, min(7200, int(round(float(iv.get("duration", 60))))))),
            "speed": round(max(0.5, min(12.0, float(iv.get("speed", 3.0)))), 1),
            "incline": round(max(0.0, min(15.0, float(iv.get("incline", 0.0)))) * 2.0) / 2.0,
        })
    prog_out = {
        "name": (str(prog.get("name", "Custom Workout")).strip() or "Custom Workout")[:40],
        "intervals": clamped_ivs,
    }
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return prog_out, elapsed_ms


async def open_live_ws(api_key: str, live_model: str) -> tuple[Any, float]:
    t0 = time.perf_counter()
    ws = await websockets.connect(
        f"{WS_BASE}?key={api_key}",
        max_size=16 * 1024 * 1024,
        ping_interval=20,
    )
    await ws.send(json.dumps(build_live_setup(live_model)))
    while True:
        raw = await asyncio.wait_for(ws.recv(), timeout=15.0)
        msg = json.loads(raw)
        if "setupComplete" in msg or "setup_complete" in msg:
            return ws, (time.perf_counter() - t0) * 1000.0


def downsample_24k_to_16k_pcm16(pcm24_bytes: bytes) -> bytes:
    n_in = len(pcm24_bytes) // 2
    samples = struct.unpack(f"<{n_in}h", pcm24_bytes[: n_in * 2])
    n_out = int(n_in * 16000 / 24000)
    out = bytearray(n_out * 2)
    step = (n_in - 1) / max(1, n_out - 1)
    for i in range(n_out):
        pos = i * step
        idx = int(pos)
        frac = pos - idx
        s0 = samples[idx]
        s1 = samples[min(idx + 1, n_in - 1)]
        val = int(round(s0 + (s1 - s0) * frac))
        struct.pack_into("<h", out, i * 2, max(-32768, min(32767, val)))
    return bytes(out)


async def measure_pcm_vs_text_delta(api_key: str, live_model: str) -> dict[str, Any]:
    """Directly compares PCM replay vs realtimeInput.text on cached workout_hill + query_greeting."""
    fixtures = [
        ("workout_hill", "python/tests/voice_audio/workout_hill.pcm", "Start a 20 minute hill workout"),
        ("query_greeting", "python/tests/voice_audio/query_greeting.pcm", "Hey, how's it going?"),
    ]
    results = []
    for fid, rel_path, text_prompt in fixtures:
        p = Path(rel_path)
        if not p.is_file():
            continue
        pcm16 = downsample_24k_to_16k_pcm16(p.read_bytes()) + b"\x00" * (16000 * 2 // 4)

        # PCM replay over pre-connected WS
        ws = None
        try:
            ws, _ = await open_live_ws(api_key, live_model)
            t_send = time.perf_counter()
            chunk_bytes = 4096  # 128 ms @ 16 kHz mono PCM16
            for off in range(0, len(pcm16), chunk_bytes):
                b64 = base64.b64encode(pcm16[off : off + chunk_bytes]).decode("ascii")
                await ws.send(json.dumps({
                    "realtimeInput": {"audio": {"mimeType": "audio/pcm;rate=16000", "data": b64}}
                }))
            pcm_first_ms = None
            while True:
                msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=15.0))
                if "toolCall" in msg or "tool_call" in msg:
                    pcm_first_ms = (time.perf_counter() - t_send) * 1000.0
                    break
                sc = msg.get("serverContent") or msg.get("server_content") or {}
                mt = sc.get("modelTurn") or sc.get("model_turn") or {}
                if any(("inlineData" in pt or "inline_data" in pt) for pt in mt.get("parts", [])):
                    pcm_first_ms = (time.perf_counter() - t_send) * 1000.0
                    break
        finally:
            if ws:
                await ws.close()

        # Text escalation over pre-connected WS
        ws = None
        try:
            ws, _ = await open_live_ws(api_key, live_model)
            t_send = time.perf_counter()
            await ws.send(json.dumps({"realtimeInput": {"text": text_prompt}}))
            text_first_ms = None
            while True:
                msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=15.0))
                if "toolCall" in msg or "tool_call" in msg:
                    text_first_ms = (time.perf_counter() - t_send) * 1000.0
                    break
                sc = msg.get("serverContent") or msg.get("server_content") or {}
                mt = sc.get("modelTurn") or sc.get("model_turn") or {}
                if any(("inlineData" in pt or "inline_data" in pt) for pt in mt.get("parts", [])):
                    text_first_ms = (time.perf_counter() - t_send) * 1000.0
                    break
        finally:
            if ws:
                await ws.close()

        results.append({
            "id": fid,
            "pcm_send_to_first_ms": round(pcm_first_ms or 0.0, 1),
            "text_send_to_first_ms": round(text_first_ms or 0.0, 1),
            "saved_ms": round((pcm_first_ms or 0.0) - (text_first_ms or 0.0), 1),
        })
    avg_saved = round(statistics.mean(r["saved_ms"] for r in results), 1) if results else 0.0
    return {"fixtures": results, "avg_pcm_overhead_ms": max(0.0, avg_saved)}


@dataclass
class CaseResult:
    id: str
    category: str
    mode: str
    vad_end_ms: float
    ws_prewarm_hit: bool
    ws_setup_ms: float
    escalate_mode: str
    send_to_first_ms: float
    live_to_tool_ms: float | None = None
    workout_gen_ms: float | None = None
    workout_gen_source: str = "none"
    total_eos_ms: float = 0.0
    valid: bool = False
    detail: str = ""
    tool_calls: list[str] = field(default_factory=list)


async def run_case(
    case: dict[str, Any],
    mode: str,
    api_key: str,
    live_model: str,
    chat_model: str,
    http_session: requests.Session,
    pcm_overhead_ms: float,
) -> CaseResult:
    cat = case["category"]
    prompt = case["prompt"]
    vad_end_ms = 576.0 if mode == "iter0" else 320.0
    use_prewarm = mode != "iter0"
    use_text_escalate = mode != "iter0"
    use_local_steady = mode != "iter0"
    use_speculative_workout = mode != "iter0"

    ws = None
    try:
        # 1. WS connection (prewarmed during speech in iter1/iter2 -> 0 ms post-EOS; cold in iter0)
        ws, raw_ws_setup_ms = await open_live_ws(api_key, live_model)
        effective_ws_setup_ms = 0.0 if use_prewarm else raw_ws_setup_ms

        # 2. Optional parallel speculative workout pre-gen starting at escalation time
        spec_task: asyncio.Task | None = None
        spec_source = "cold_rest"
        local_prog: dict[str, Any] | None = None
        if cat in ("custom_workout", "steady_workout") and use_local_steady:
            t_loc = time.perf_counter()
            local_prog = try_build_local_steady_state(prompt)
            if local_prog is not None:
                spec_source = "local"
                local_ms = (time.perf_counter() - t_loc) * 1000.0
        if cat in ("custom_workout", "steady_workout") and local_prog is None and use_speculative_workout:
            spec_source = "speculative_hit"
            spec_task = asyncio.create_task(
                asyncio.to_thread(rest_generate_workout, http_session, api_key, chat_model, prompt, mode)
            )

        # 3. Send escalated utterance over Live WS (with immediate audioStreamEnd signal in iter2)
        t_send = time.perf_counter()
        await ws.send(json.dumps({"realtimeInput": {"text": prompt}}))
        if mode == "iter2":
            await ws.send(json.dumps({"realtimeInput": {"audioStreamEnd": True}}))

        first_audio_ms: float | None = None
        tool_call_ms: float | None = None
        tool_calls: list[str] = []
        workout_gen_ms: float | None = None
        workout_loaded_ms: float | None = None
        program_valid = True
        detail = ""

        while True:
            raw = await asyncio.wait_for(ws.recv(), timeout=20.0)
            msg = json.loads(raw)
            now_ms = (time.perf_counter() - t_send) * 1000.0

            tc = msg.get("toolCall") or msg.get("tool_call")
            if tc and tc.get("functionCalls"):
                if tool_call_ms is None:
                    tool_call_ms = now_ms
                responses = []
                for fc in tc["functionCalls"]:
                    fname = fc.get("name", "")
                    fid = fc.get("id")
                    fargs = fc.get("args") or {}
                    tool_calls.append(fname)
                    if fname in ("start_workout", "generate_workout"):
                        desc = str(fargs.get("description") or prompt)
                        if use_local_steady and local_prog is not None:
                            prog = local_prog
                            workout_gen_ms = 0.2
                            spec_source = "local"
                        elif use_local_steady and try_build_local_steady_state(desc) is not None:
                            prog = try_build_local_steady_state(desc)
                            workout_gen_ms = 0.2
                            spec_source = "local"
                        elif spec_task is not None:
                            prog, workout_gen_ms = await spec_task
                            spec_task = None
                            spec_source = "speculative_hit"
                        else:
                            # Cold REST call (new session in iter0, keep-alive in iter1/2)
                            s = requests.Session() if mode == "iter0" else http_session
                            try:
                                prog, workout_gen_ms = await asyncio.to_thread(
                                    rest_generate_workout, s, api_key, chat_model, desc, mode
                                )
                            finally:
                                if mode == "iter0":
                                    s.close()
                            spec_source = "cold_rest"
                        ok, msg_detail = validate_program(
                            prog,
                            expected_min=case.get("expected_min"),
                            expected_speed=case.get("expected_speed"),
                            expected_incline=case.get("expected_incline"),
                            steady_state=(cat == "steady_workout"),
                        )
                        program_valid = ok
                        detail = f"{prog['name']} [{msg_detail}]"
                        # ~15 ms LAN POST /api/program/load
                        workout_loaded_ms = (time.perf_counter() - t_send) * 1000.0 + 15.0
                        resp_text = f"Started '{prog['name']}': {len(prog['intervals'])} intervals. Loaded and ready."
                    else:
                        resp_text = "OK"
                    resp_obj: dict[str, Any] = {"name": fname, "response": {"result": resp_text}}
                    if fid is not None:
                        resp_obj["id"] = fid
                    responses.append(resp_obj)
                await ws.send(json.dumps({"toolResponse": {"functionResponses": responses}}))
                if cat in ("custom_workout", "steady_workout") and workout_loaded_ms is not None:
                    break

            sc = msg.get("serverContent") or msg.get("server_content")
            if sc:
                mt = sc.get("modelTurn") or sc.get("model_turn") or {}
                for pt in mt.get("parts", []):
                    if ("inlineData" in pt or "inline_data" in pt) and first_audio_ms is None:
                        first_audio_ms = now_ms
                        if cat == "qa":
                            detail = "audio_received"
                if cat == "qa" and first_audio_ms is not None:
                    break
                if sc.get("turnComplete") or sc.get("turn_complete"):
                    break

        if spec_task is not None and not spec_task.done():
            spec_task.cancel()

        extra_pcm_ms = pcm_overhead_ms if not use_text_escalate else 0.0
        if cat == "qa":
            send_to_first = (first_audio_ms or 0.0) + extra_pcm_ms
            total_ms = vad_end_ms + effective_ws_setup_ms + send_to_first
            valid = (first_audio_ms is not None) and (len(tool_calls) == 0)
            if not valid:
                detail = f"FAIL first_audio={first_audio_ms} tool_calls={tool_calls}"
        else:
            send_to_first = (tool_call_ms or 0.0) + extra_pcm_ms
            total_ms = vad_end_ms + effective_ws_setup_ms + (workout_loaded_ms or 0.0) + extra_pcm_ms
            valid = program_valid and any(t in ("start_workout", "generate_workout") for t in tool_calls)
            if not valid and not detail:
                detail = f"FAIL tool_calls={tool_calls}"

        return CaseResult(
            id=case["id"],
            category=cat,
            mode=mode,
            vad_end_ms=vad_end_ms,
            ws_prewarm_hit=use_prewarm,
            ws_setup_ms=round(effective_ws_setup_ms, 1),
            escalate_mode="text" if use_text_escalate else "pcm",
            send_to_first_ms=round(send_to_first, 1),
            live_to_tool_ms=round(tool_call_ms, 1) if tool_call_ms is not None else None,
            workout_gen_ms=round(workout_gen_ms, 1) if workout_gen_ms is not None else None,
            workout_gen_source=spec_source if cat != "qa" else "none",
            total_eos_ms=round(total_ms, 1),
            valid=valid,
            detail=detail,
            tool_calls=tool_calls,
        )
    finally:
        if ws is not None:
            await ws.close()


def percentile(vals: list[float], p: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    idx = min(len(s) - 1, max(0, int(math.ceil((p / 100.0) * len(s))) - 1))
    return round(s[idx], 1)


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["iter0", "iter1", "iter2"], default="iter0")
    parser.add_argument("--live-model", default=LIVE_MODEL_DEFAULT)
    parser.add_argument("--chat-model", default=CHAT_MODEL_DEFAULT)
    parser.add_argument("--json-out", default="")
    parser.add_argument("--skip-pcm-probe", action="store_true")
    args = parser.parse_args()

    api_key = load_api_key()
    http_session = requests.Session()
    try:
        # Warm HTTP/2/TLS keep-alive pool for iter1/iter2 (mirrors OkHttp prewarm)
        if args.mode != "iter0":
            try:
                http_session.head("https://generativelanguage.googleapis.com/", timeout=5)
            except Exception:
                pass

        pcm_probe = {"fixtures": [], "avg_pcm_overhead_ms": 0.0}
        if not args.skip_pcm_probe and args.mode == "iter0":
            pcm_probe = await measure_pcm_vs_text_delta(api_key, args.live_model)
            print(f"[PCM vs Text Probe] {json.dumps(pcm_probe)}")

        results: list[CaseResult] = []
        for case in EVAL_CASES:
            res = await run_case(
                case=case,
                mode=args.mode,
                api_key=api_key,
                live_model=args.live_model,
                chat_model=args.chat_model,
                http_session=http_session,
                pcm_overhead_ms=pcm_probe["avg_pcm_overhead_ms"],
            )
            results.append(res)
            status = "PASS" if res.valid else "FAIL"
            print(
                f"  [{status}] {res.id:20s} cat={res.category:14s} "
                f"total={res.total_eos_ms:6.1f}ms "
                f"(vad={res.vad_end_ms:.0f} ws={res.ws_setup_ms:.0f} "
                f"live={res.send_to_first_ms:.0f} gen={res.workout_gen_ms or 0:.0f} "
                f"src={res.workout_gen_source}) -> {res.detail}"
            )

        summary: dict[str, Any] = {"mode": args.mode, "pcm_probe": pcm_probe, "categories": {}}
        print(f"\n=== SUMMARY ({args.mode}) ===")
        for cat in ["qa", "custom_workout", "steady_workout"]:
            subset = [r for r in results if r.category == cat]
            totals = [r.total_eos_ms for r in subset]
            ok_cnt = sum(1 for r in subset if r.valid)
            p50 = round(statistics.median(totals), 1) if totals else 0.0
            p95 = percentile(totals, 95)
            summary["categories"][cat] = {
                "pass": ok_cnt,
                "total": len(subset),
                "p50_ms": p50,
                "p95_ms": p95,
                "min_ms": round(min(totals), 1) if totals else 0.0,
                "max_ms": round(max(totals), 1) if totals else 0.0,
            }
            print(f"  {cat:16s}: {ok_cnt}/{len(subset)} PASS | p50={p50:6.1f} ms | p95={p95:6.1f} ms")

        total_pass = sum(1 for r in results if r.valid)
        print(f"  OVERALL         : {total_pass}/{len(results)} PASS")

        if args.json_out:
            out_path = Path(args.json_out)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(
                json.dumps({"summary": summary, "cases": [asdict(r) for r in results]}, indent=2),
                encoding="utf-8",
            )
        return 0 if total_pass == len(results) else 1
    finally:
        http_session.close()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
