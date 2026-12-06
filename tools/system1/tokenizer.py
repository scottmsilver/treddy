"""Deterministic word tokenizer shared bit-for-bit between Python and Android Kotlin.

Contract (stored in kotlin/app/src/main/assets/system1/system1_vocab.json):
1. Lowercase input text (ASCII / Locale.ROOT).
2. Normalize curly apostrophes (U+2018, U+2019) to ASCII apostrophe "'".
3. Replace any character outside [a-z0-9'.\\s] with a single space " ".
4. Replace any "." not strictly between two ASCII digits with a space:
   regex: (?<![0-9])\\.|\\.(?![0-9]) -> " "
5. Replace any "'" not strictly between two ASCII letters with a space:
   regex: (?<![a-z])'|'(?![a-z]) -> " "
6. Split on ASCII/Unicode whitespace and drop empty tokens.
7. Map each token via vocab (missing -> <UNK>=1), truncate to max_len=32,
   and right-pad with <PAD>=0 to length 32.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

PAD_TOKEN = "<PAD>"
UNK_TOKEN = "<UNK>"
PAD_ID = 0
UNK_ID = 1
MAX_LEN = 32

LABELS: list[str] = [
    "IGNORE",
    "SET_SPEED",
    "SPEED_UP",
    "SPEED_DOWN",
    "SET_INCLINE",
    "INCLINE_UP",
    "INCLINE_DOWN",
    "PAUSE",
    "RESUME",
    "STOP",
    "SKIP_INTERVAL",
    "PREV_INTERVAL",
    "EXTEND_INTERVAL",
    "STATUS_QUERY",
    "ESCALATE_SYS2",
]

LABEL_TO_ID: dict[str, int] = {label: i for i, label in enumerate(LABELS)}

CONTEXT_FEATURES: list[str] = [
    "is_workout_active",
    "is_paused",
    "post_wake_word",
    "had_recent_treddy_turn",
]

# Exact regex rules documented in system1_vocab.json so Kotlin matches bit-for-bit.
_RE_NON_ALLOWED = re.compile(r"[^a-z0-9'.\s]")
_RE_NON_DECIMAL_DOT = re.compile(r"(?<![0-9])\.|\.(?![0-9])")
_RE_EDGE_APOSTROPHE = re.compile(r"(?<![a-z])'|'(?![a-z])")
_RE_WHITESPACE = re.compile(r"\s+")


def normalize_and_split(text: str) -> list[str]:
    """Deterministically normalize text and split into tokens."""
    if not text:
        return []
    s = text.lower()
    s = s.replace("\u2018", "'").replace("\u2019", "'")
    s = _RE_NON_ALLOWED.sub(" ", s)
    s = _RE_NON_DECIMAL_DOT.sub(" ", s)
    s = _RE_EDGE_APOSTROPHE.sub(" ", s)
    s = s.strip()
    if not s:
        return []
    return [tok for tok in _RE_WHITESPACE.split(s) if tok]


def encode_tokens(
    tokens: Sequence[str],
    vocab: Mapping[str, int],
    max_len: int = MAX_LEN,
) -> list[int]:
    """Map tokens to fixed-length token_ids with <UNK>=1 and right-pad <PAD>=0."""
    ids = [int(vocab.get(tok, UNK_ID)) for tok in tokens[:max_len]]
    if len(ids) < max_len:
        ids.extend([PAD_ID] * (max_len - len(ids)))
    return ids


def tokenize_to_ids(
    text: str,
    vocab: Mapping[str, int],
    max_len: int = MAX_LEN,
) -> list[int]:
    """Full text -> fixed-length int64 token ID list."""
    return encode_tokens(normalize_and_split(text), vocab, max_len=max_len)


def numeric_domain_tokens() -> list[str]:
    """Explicit numeric tokens guaranteed to exist in vocab (speeds, inclines, durations, traps)."""
    toks: list[str] = []
    # Integers 0..120 (covers speeds, inclines, durations in seconds/minutes, speed limits, etc.)
    for i in range(0, 121):
        toks.append(str(i))
    # Common larger integers for traps/calories/workouts
    for i in (150, 180, 200, 240, 250, 300, 360, 400, 500, 600, 1000, 2000):
        toks.append(str(i))
    # Decimals 0.0..15.0 in 0.1 increments (all valid treadmill speeds & inclines)
    for tenths in range(0, 151):
        toks.append(f"{tenths // 10}.{tenths % 10}")
    # Quarter increments 0.25..12.75
    for whole in range(0, 13):
        toks.append(f"{whole}.25")
        toks.append(f"{whole}.75")
    # Common running race distances
    toks.extend(["5k", "10k", "2k", "3k", "15k", "21k", "42k"])
    return toks


def build_vocab(
    domain_texts: Iterable[str],
    background_texts: Iterable[str],
    max_vocab_size: int = 4096,
    min_background_freq: int = 2,
) -> dict[str, int]:
    """Build deterministic vocab strictly from training split texts + numeric domain tokens.

    Priority order:
    1. Special tokens: <PAD>=0, <UNK>=1
    2. All tokens appearing in domain training texts (commands, traps, sys2)
    3. All numeric domain tokens (0..120, 0.0..15.0, 5k/10k)
    4. Most frequent background English tokens (LibriSpeech train-clean-100) up to max_vocab_size
    """
    vocab: dict[str, int] = {PAD_TOKEN: PAD_ID, UNK_TOKEN: UNK_ID}

    def add_token(tok: str) -> None:
        if tok not in vocab and len(vocab) < max_vocab_size:
            vocab[tok] = len(vocab)

    domain_counts: Counter[str] = Counter()
    for text in domain_texts:
        domain_counts.update(normalize_and_split(text))

    # Deterministic order: descending frequency, then lexicographical
    for tok, _ in sorted(domain_counts.items(), key=lambda kv: (-kv[1], kv[0])):
        add_token(tok)

    for tok in numeric_domain_tokens():
        add_token(tok)

    bg_counts: Counter[str] = Counter()
    for text in background_texts:
        bg_counts.update(normalize_and_split(text))

    for tok, freq in sorted(bg_counts.items(), key=lambda kv: (-kv[1], kv[0])):
        if freq < min_background_freq:
            break
        add_token(tok)

    return vocab


def build_tokenizer_test_vectors(vocab: Mapping[str, int]) -> list[dict[str, Any]]:
    """Canonical test vectors embedded in system1_vocab.json for Python/Kotlin parity tests."""
    samples = [
        "Set speed to 4.5 mph!",
        "What's my incline?",
        "Don't stop believing...",
        "Can you bump the speed up to 6.2?",
        "In climb three point five.",
        "I\u2019m running late, pause the movie!",
        "twenty-five minute hill workout",
        "   'STOP'  ",
        "",
        "dr. smith said 55% is 3.25 miles per hour",
        " ".join(["word"] * 40),
        "xyzzy_unseen_token 4.5",
    ]
    vectors: list[dict[str, Any]] = []
    for text in samples:
        tokens = normalize_and_split(text)
        token_ids = encode_tokens(tokens, vocab, max_len=MAX_LEN)
        vectors.append(
            {
                "text": text,
                "tokens": tokens[:MAX_LEN],
                "token_ids": token_ids,
            }
        )
    return vectors


def tokenizer_spec_dict() -> dict[str, Any]:
    """Machine- and human-readable tokenizer specification for system1_vocab.json."""
    return {
        "version": 1,
        "max_len": MAX_LEN,
        "pad_token": PAD_TOKEN,
        "pad_id": PAD_ID,
        "unk_token": UNK_TOKEN,
        "unk_id": UNK_ID,
        "steps": [
            "lowercase (Locale.ROOT)",
            "replace Unicode curly apostrophes U+2018 and U+2019 with ASCII apostrophe '",
            "regex replace [^a-z0-9'.\\s] with single space ' '",
            "regex replace (?<![0-9])\\.|\\.(?![0-9]) with single space ' ' (keeps decimal points strictly between digits)",
            "regex replace (?<![a-z])'|'(?![a-z]) with single space ' ' (keeps intra-word apostrophes like don't, what's)",
            "trim and split on \\s+, dropping empty tokens",
            "map each token via vocab (default unk_id=1), truncate to 32, right-pad with pad_id=0 to length 32",
        ],
        "slot_parsing_note": (
            "Downstream numeric slot parsers (e.g. System1SlotParser) MUST parse raw transcript text "
            "rather than normalized tokens, because standalone leading dots such as '.5' are stripped "
            "to '5' by step 4."
        ),
        "regexes": {
            "non_allowed": r"[^a-z0-9'.\s]",
            "non_decimal_dot": r"(?<![0-9])\.|\.(?![0-9])",
            "edge_apostrophe": r"(?<![a-z])'|'(?![a-z])",
            "whitespace": r"\s+",
        },
    }


def save_vocab_json(
    path: Path,
    vocab: Mapping[str, int],
    thresholds: Mapping[str, Any],
    extra_metadata: Mapping[str, Any] | None = None,
) -> None:
    """Write system1_vocab.json matching the exact shared contract."""
    payload: dict[str, Any] = {
        "schema_version": 1,
        "model_file": "system1_router.onnx",
        "opset": 13,
        "inputs": {
            "token_ids": {"dtype": "int64", "shape": [1, MAX_LEN]},
            "context": {
                "dtype": "float32",
                "shape": [1, len(CONTEXT_FEATURES)],
                "features": list(CONTEXT_FEATURES),
            },
        },
        "outputs": {
            "logits": {"dtype": "float32", "shape": [1, len(LABELS)]},
        },
        "labels": list(LABELS),
        "tokenizer": tokenizer_spec_dict(),
        "thresholds": dict(thresholds),
        "vocab": dict(vocab),
        "tokenizer_test_vectors": build_tokenizer_test_vectors(vocab),
    }
    if extra_metadata:
        payload["metadata"] = dict(extra_metadata)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def load_vocab_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))
