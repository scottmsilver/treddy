"""Deterministic, leak-free prefix-vs-complete dataset builder for System 1 End-of-Turn (EOT).

Strictly preserves the train / dev / test split boundaries from `/tmp/system1-train/splits.json`
so zero phrase templates or test utterances ever leak across splits.

Binary labels:
  0 = INCOMPLETE_OR_OPEN  (incomplete command prefixes, dangling connectors, System 2 prompts & prefixes,
                           room/TV chatter, negated traps, advice questions)
  1 = COMPLETE_ATOMIC     (complete, slot-valid direct System 1 commands and explicit dismiss phrases)
"""

from __future__ import annotations

import json
import random
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from tools.system1.dataset import DEFAULT_TRAIN_DIR, Sample, load_splits
from tools.system1.tokenizer import normalize_and_split

DEFAULT_EOT_DIR = Path("/tmp/theta-3b-work/system1_eot")

# Direct System 1 intents that are valid atomic local commands when complete
COMPLETE_ELIGIBLE_INTENTS: set[str] = {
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
}

# Tokens that indicate a dangling/incomplete trailing phrase (never complete at 192 ms)
DANGLING_TAIL_TOKENS: set[str] = {
    "to", "at", "by", "for", "with", "and", "or", "then", "point", "dot",
    "a", "an", "the", "of", "from", "minus", "plus", "please", "can", "could", "would",
    "my", "your", "this", "that", "in", "on", "into", "about", "like", "just",
    "miles", "per",
}

# Explicit dismiss phrases that are complete atomic local actions in post-wake mode
DISMISS_COMPLETE_PHRASES: dict[str, list[str]] = {
    "train": [
        "never mind", "nevermind", "cancel", "dismiss", "forget it", "nothing",
        "stop listening", "quit listening", "close the mic", "close mic",
        "turn off the mic", "mute the mic", "mute", "go to sleep", "stand down",
        "that's all", "we're done", "i'm done", "done listening", "all good",
        "i'm good", "no thanks", "please cancel", "okay never mind", "never mind thanks",
    ],
    "dev": [
        "stop listening to me", "close the microphone", "turn off microphone",
        "please never mind", "actually never mind", "that's all thanks",
    ],
    "test": [
        "quit listening to me", "close microphone", "turn off mic",
        "mute mic", "okay cancel", "i'm done listening",
    ],
}

TRAILING_CONNECTORS = ("and", "then", "for", "at", "with", "to", "or", "by")

NUMERIC_SLOT_INTENTS = {"SET_SPEED", "SET_INCLINE", "EXTEND_INTERVAL"}
NUMBER_WORDS = {
    "zero", "oh", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine",
    "ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen",
    "eighteen", "nineteen", "twenty", "thirty", "forty", "fifty", "sixty", "half", "quarter",
    "flat", "level", "tree", "fore", "for", "too", "won", "ate",
}


@dataclass(frozen=True)
class EotSample:
    text: str
    context: list[float]
    label: int  # 0 = INCOMPLETE_OR_OPEN, 1 = COMPLETE_ATOMIC
    split: str
    bucket: str  # complete_cmd | complete_dismiss | incomplete_prefix | trailing_connector | sys2_full | sys2_prefix | ignore_or_trap


def _has_numeric_or_flat_token(tokens: list[str]) -> bool:
    for i, t in enumerate(tokens):
        if t in ("for", "too"):
            # STT homophones for 4 / 2 when followed by unit or preceded by to/at/speed/incline
            nxt = tokens[i + 1] if i + 1 < len(tokens) else ""
            prv = tokens[i - 1] if i > 0 else ""
            if nxt in ("percent", "mph", "miles", "point", "and", "minute", "minutes", "second", "seconds") or prv in ("to", "at", "speed", "incline", "grade", "climb"):
                return True
            continue
        if t in NUMBER_WORDS:
            return True
        try:
            float(t)
            return True
        except ValueError:
            continue
    return False


def _is_incomplete_prefix(prefix_tokens: list[str], full_intent: str) -> bool:
    """Return True when `prefix_tokens` is genuinely an incomplete prefix of `full_intent`."""
    if not prefix_tokens:
        return True
    last = prefix_tokens[-1]
    if last in DANGLING_TAIL_TOKENS:
        return True
    if full_intent in NUMERIC_SLOT_INTENTS and not _has_numeric_or_flat_token(prefix_tokens):
        return True
    # E.g. "add two" / "extend five" missing unit ("minutes" / "seconds")
    if full_intent == "EXTEND_INTERVAL":
        has_unit = any(t in {"minute", "minutes", "min", "mins", "second", "seconds", "sec", "secs"} for t in prefix_tokens)
        if not has_unit:
            return True
    # E.g. "what is" / "how fast" / "how much"
    if full_intent == "STATUS_QUERY" and len(prefix_tokens) <= 2:
        return True
    # E.g. "speed up by" / "slow" / "incline" / "skip" -> wait: bare "skip" is complete, bare "slow" or "incline" is incomplete
    if prefix_tokens in (["slow"], ["speed"], ["incline"], ["grade"], ["set"], ["go"], ["make"], ["make", "it"], ["turn"], ["turn", "it"], ["bring"], ["bring", "it"], ["put"], ["put", "it"], ["change"], ["bump"], ["bump", "it"], ["raise"], ["lower"], ["increase"], ["decrease"], ["drop"], ["cut"], ["add"], ["extend"], ["shorten"], ["next"], ["previous"], ["prev"], ["back"]):
        return True
    return False


def _build_split_examples(
    samples: list[Sample],
    split_name: str,
    rng: random.Random,
) -> list[EotSample]:
    out: list[EotSample] = []
    seen_keys: set[tuple[str, int]] = set()

    def add(text: str, ctx: list[float], label: int, bucket: str) -> None:
        norm = " ".join(normalize_and_split(text))
        if not norm:
            return
        key = (norm, label)
        if key in seen_keys:
            return
        seen_keys.add(key)
        # Always evaluate EOT in post-wake context (post_wake_word = 1.0)
        pw_ctx = [float(ctx[0]), float(ctx[1]), 1.0, float(ctx[3])]
        out.append(EotSample(text=norm, context=pw_ctx, label=label, split=split_name, bucket=bucket))

    for s in samples:
        toks = normalize_and_split(s.text)
        if not toks:
            continue

        if s.label in COMPLETE_ELIGIBLE_INTENTS and s.bucket == "direct_cmd":
            # 1. Full complete atomic command -> label 1 (unless ends in dangling token)
            if toks[-1] not in DANGLING_TAIL_TOKENS:
                add(s.text, s.context, 1, "complete_cmd")

            # 2. Incomplete strict prefixes -> label 0
            for k in range(1, len(toks)):
                pref = toks[:k]
                if _is_incomplete_prefix(pref, s.label):
                    add(" ".join(pref), s.context, 0, "incomplete_prefix")

            # 3. Synthetic mid-decimal / trailing-connector traps -> label 0
            if toks[-1] not in DANGLING_TAIL_TOKENS and rng.random() < 0.25:
                conn = rng.choice(TRAILING_CONNECTORS)
                add(f"{' '.join(toks)} {conn}", s.context, 0, "trailing_connector")
            if s.label in ("SET_SPEED", "SET_INCLINE") and rng.random() < 0.30:
                add(f"{' '.join(toks)} point", s.context, 0, "incomplete_prefix")
                add(f"{' '.join(toks)} and a", s.context, 0, "incomplete_prefix")

        elif s.label == "ESCALATE_SYS2":
            # Full System 2 utterance -> label 0 (NEVER cut off at 192 ms!)
            add(s.text, s.context, 0, "sys2_full")
            # Only take opening prefixes of non-compound System 2 prompts (or prefixes ending at 'and'/'then')
            # so a standalone complete atomic command like "please pause the treadmill" from a compound
            # sentence ("please pause the treadmill and...") is never contradicted as label 0.
            is_compound = "compound" in s.template_id or " and " in s.text.lower() or " then " in s.text.lower()
            if not is_compound and len(toks) >= 3:
                for k in (1, 2, 3):
                    if k < len(toks):
                        add(" ".join(toks[:k]), s.context, 0, "sys2_prefix")
            elif is_compound:
                for idx_c, tok_c in enumerate(toks):
                    if tok_c in ("and", "then") and 1 <= idx_c < len(toks) - 1:
                        add(" ".join(toks[: idx_c + 1]), s.context, 0, "sys2_prefix")
                        break

        else:
            # IGNORE / hard traps / negated traps / advice questions / LibriSpeech -> label 0
            if rng.random() < 0.45 or s.bucket in ("hard_trap", "hard_trap_wake", "neg_dismiss_trap", "neg_dismiss_trap_wake", "advice_trap", "advice_trap_wake"):
                add(s.text, s.context, 0, "ignore_or_trap")

    # Add split-disjoint complete dismiss phrases (label 1) + their 1-word incomplete prefixes (label 0)
    for phrase in DISMISS_COMPLETE_PHRASES.get(split_name, []):
        toks = normalize_and_split(phrase)
        add(phrase, [1.0, 0.0, 1.0, 0.0], 1, "complete_dismiss")
        if len(toks) >= 2 and toks[0] in ("never", "turn", "close", "go", "stop", "quit", "stand", "please", "okay", "actually"):
            if toks[0] != "stop":  # bare "stop" is a complete STOP command!
                add(toks[0], [1.0, 0.0, 1.0, 0.0], 0, "incomplete_prefix")

    return out


def build_and_save_eot_splits(
    sys1_train_dir: Path = DEFAULT_TRAIN_DIR,
    out_dir: Path = DEFAULT_EOT_DIR,
    seed: int = 2026,
    force: bool = False,
) -> dict[str, list[EotSample]]:
    """Build and cache strictly split-disjoint EOT train/dev/test splits."""
    out_dir.mkdir(parents=True, exist_ok=True)
    splits_path = out_dir / "eot_splits.json"
    if splits_path.is_file() and not force:
        return load_eot_splits(splits_path)

    sys1_splits_path = sys1_train_dir / "splits.json"
    if not sys1_splits_path.is_file():
        from tools.system1.dataset import build_and_save_splits

        build_and_save_splits(out_dir=sys1_train_dir)

    sys1_splits = load_splits(sys1_splits_path)
    rng = random.Random(seed)
    result: dict[str, list[EotSample]] = {}
    for split_name in ("train", "dev", "test"):
        result[split_name] = _build_split_examples(sys1_splits[split_name], split_name, rng)

    # Resolve any accidental label collision on the exact same normalized string within a split
    # (conservatively prefer label 0 = INCOMPLETE_OR_OPEN so precision stays high!)
    for split_name, items in result.items():
        by_text: dict[str, EotSample] = {}
        for item in items:
            prev = by_text.get(item.text)
            if prev is None or item.label < prev.label:
                by_text[item.text] = item
        result[split_name] = list(by_text.values())

    # Enforce 0% overlap of dev/test strings with train
    train_texts = {s.text for s in result["train"]}
    result["dev"] = [s for s in result["dev"] if s.text not in train_texts]
    dev_texts = {s.text for s in result["dev"]}
    result["test"] = [s for s in result["test"] if s.text not in train_texts and s.text not in dev_texts]

    payload = {k: [asdict(s) for s in v] for k, v in result.items()}
    splits_path.write_text(json.dumps(payload), encoding="utf-8")
    for k, v in result.items():
        n_pos = sum(1 for s in v if s.label == 1)
        print(f"EOT split '{k}': {len(v):,} examples ({n_pos:,} complete, {len(v) - n_pos:,} incomplete/open)", flush=True)
    return result


def load_eot_splits(path: Path = DEFAULT_EOT_DIR / "eot_splits.json") -> dict[str, list[EotSample]]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    return {k: [EotSample(**row) for row in rows] for k, rows in raw.items()}


if __name__ == "__main__":
    build_and_save_eot_splits(force=True)
