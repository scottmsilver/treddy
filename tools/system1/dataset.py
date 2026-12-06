"""Permissively licensed, strictly template-disjoint dataset pipeline for Treddy System 1.

Data provenance (100% strictly permissive — zero NC/SA/unknown):
1. Original synthetic treadmill commands, STT homophone augmentations, hard
   adversarial negative traps, conversational room/TV chatter, and System 2
   coaching/workout/compound utterances authored directly in this file
   (Apache License 2.0, repository original).
2. LibriSpeech ASR Corpus transcripts (OpenSLR SLR12, Panayotov et al., 2015),
   licensed under CC BY 4.0, using the official speaker- and book-disjoint
   train.100 / validation (clean+other) / test (clean+other) splits.

Zero-leakage guarantees enforced programmatically:
- Every synthetic class partitions phrasings at the template-family level
  into strictly disjoint train / dev / test lists.
- Every hard-negative trap category partitions trap patterns into strictly
  disjoint train / dev / test lists (the canonical traps from the spec live
  strictly in held-out test).
- Normalized text strings are checked for 0% overlap across train, dev, and test.
"""

from __future__ import annotations

import glob
import json
import random
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterable, Sequence

from tools.system1.tokenizer import LABEL_TO_ID, LABELS, normalize_and_split

DEFAULT_TRAIN_DIR = Path("/tmp/system1-train")
DEFAULT_LIBRISPEECH_CACHE = Path("/tmp/hey-treddy-train/datasets/librispeech_hf")

# Context presets: [is_workout_active, is_paused, post_wake_word, had_recent_treddy_turn]
CTX_HF_RUN = [1.0, 0.0, 0.0, 0.0]
CTX_HF_PAUSED = [1.0, 1.0, 0.0, 0.0]
CTX_HF_RECENT = [1.0, 0.0, 0.0, 1.0]
CTX_HF_PAUSED_RECENT = [1.0, 1.0, 0.0, 1.0]
CTX_IDLE_NO_WAKE = [0.0, 0.0, 0.0, 0.0]
CTX_WAKE_RUN = [1.0, 0.0, 1.0, 0.0]
CTX_WAKE_PAUSED = [1.0, 1.0, 1.0, 0.0]
CTX_WAKE_IDLE = [0.0, 0.0, 1.0, 0.0]
CTX_WAKE_RECENT = [1.0, 0.0, 1.0, 1.0]

_KEYWORD_RE = re.compile(
    r"\b(stop|pause|speed|faster|slower|slow|fast|incline|inclined|flat|"
    r"flatter|steep|steeper|grade|slope|hill|skip|resume|continue|extend|"
    r"interval|status|miles|running|calories|workout|treadmill|add|back|next|"
    r"previous|time|left|break|hold|zero|half|minute|minutes|second|seconds)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Sample:
    text: str
    context: list[float]
    label: str
    label_id: int
    split: str
    bucket: str  # direct_cmd | hard_trap | librispeech | chatter | sys2_explicit | sys2_wake_chatter | empty_filler
    template_id: str


# ---------------------------------------------------------------------------
# Number & STT verbalization pools (partitioned or broadly sampled)
# ---------------------------------------------------------------------------

SPEED_DIGIT_VALS = [
    "1", "1.5", "2", "2.2", "2.5", "2.8", "3", "3.0", "3.2", "3.5", "3.8",
    "4", "4.0", "4.2", "4.5", "4.8", "5", "5.0", "5.2", "5.5", "5.8",
    "6", "6.0", "6.2", "6.5", "6.8", "7", "7.0", "7.5", "8", "8.5",
    "9", "9.5", "10", "10.5", "11", "12",
]

SPEED_SPOKEN_VALS = [
    "half", "a half", "zero point five", "point five",
    "one", "one point five", "one and a half",
    "two", "two point five", "two and a half",
    "three", "three point zero", "three point two", "three point five",
    "three and a half", "three and a quarter",
    "four", "four point zero", "four point two", "four point five",
    "four and a half", "four and a quarter", "four point eight",
    "five", "five point zero", "five point oh", "five point five",
    "five and a half", "six", "six point oh", "six point two", "six point five",
    "six and a half", "seven", "seven point five", "seven and a half",
    "eight", "eight point five", "nine", "ten",
]

# Realistic ASR/STT homophones & misrecognitions for speed numbers
SPEED_STT_VALS = [
    "for point five", "for and a half", "tree", "tree point five",
    "tree mph", "won point five", "ate", "ate point five", "too point five",
    "free point five", "for mph", "tree miles per hour", "for point too",
    "five point oh", "six point too", "to point five",
]

SPEED_DELTA_VALS = [
    "0.1", "0.2", "0.5", "1", "1.5", "2",
    "point one", "point two", "point five", "half", "half a", "a half",
    "one", "one and a half", "two", "a little", "a bit", "a notch",
    "point for", "won", "too",
]

INCLINE_DIGIT_VALS = [
    "0", "0.5", "1", "1.5", "2", "2.5", "3", "3.5", "4", "4.5",
    "5", "5.5", "6", "6.5", "7", "7.5", "8", "9", "10", "11", "12", "13", "14", "15",
]

INCLINE_SPOKEN_VALS = [
    "zero", "one", "one point five", "one and a half",
    "two", "two point five", "two and a half",
    "three", "three point five", "three and a half",
    "four", "four point five", "four and a half",
    "five", "six", "seven", "eight", "nine", "ten", "twelve", "fifteen",
]

INCLINE_STT_VALS = [
    "tree", "for", "won", "ate", "too", "tree point five", "for point five",
    "free", "oh", "zero percent", "tree percent", "for percent",
]

INCLINE_DELTA_VALS = [
    "0.5", "1", "1.5", "2", "3",
    "half a", "point five", "one", "two", "three", "won", "too", "tree",
]

DURATION_VALS = [
    "15 seconds", "20 seconds", "30 seconds", "45 seconds", "60 seconds", "90 seconds",
    "1 minute", "2 minutes", "3 minutes", "4 minutes", "5 minutes", "10 minutes",
    "a minute", "half a minute", "thirty seconds", "forty five seconds",
    "sixty seconds", "one minute", "two minutes", "three minutes", "five minutes",
    "won minute", "too minutes", "tree minutes", "thirty second", "a couple minutes",
]

WORKOUT_DURATIONS = [
    "10", "15", "20", "25", "30", "35", "40", "45", "60",
    "fifteen", "twenty", "twenty five", "thirty", "forty five",
]

WORKOUT_TYPES = [
    "hill", "hiit", "interval", "tempo", "fat burn", "recovery", "endurance",
    "sprint", "pyramid", "rolling hills", "beginner jog", "incline walk",
    "5k training", "10k prep", "zone 2", "speed work", "threshold", "fartlek",
]

# Polite / conversational wrappers — shared English politeness framing across splits,
# while core command template families remain 100% strictly disjoint.
WRAPPERS_TRAIN = ["", "", "", "please ", "hey ", "treddy ", "hey treddy ", "ok ", "okay ", "uh ", "can you ", "could you ", "would you "]
WRAPPERS_DEV = ["", "", "please ", "treddy ", "um ", "could you "]
WRAPPERS_TEST = ["", "", "please ", "hey treddy ", "treddy ", "would you "]

SUFFIXES_TRAIN = ["", "", "", " please", " now", " treddy", " for me", " right now"]
SUFFIXES_DEV = ["", "", " please", " right now"]
SUFFIXES_TEST = ["", "", " please", " now"]


# ---------------------------------------------------------------------------
# Strictly template-family-disjoint definitions per class
# Every template in train / dev / test has a unique phrasing construction.
# ---------------------------------------------------------------------------

DIRECT_CMD_TEMPLATES: dict[str, dict[str, list[str]]] = {
    "SET_SPEED": {
        "train": [
            "set speed to {spd}",
            "set the speed to {spd}",
            "set speed to {spd} mph",
            "set the speed to {spd} miles per hour",
            "speed {spd}",
            "speed to {spd}",
            "speed {spd} mph",
            "speed {spd} miles per hour",
            "speed {spd} miles an hour",
            "{spd} mph",
            "{spd} miles per hour",
            "{spd} miles an hour",
            "go {spd}",
            "go {spd} mph",
            "go to {spd}",
            "go to {spd} mph",
            "put speed at {spd}",
            "put the speed at {spd}",
            "put it at {spd}",
            "put it at {spd} mph",
            "make speed {spd}",
            "make the speed {spd}",
            "change speed to {spd}",
            "change the speed to {spd} mph",
            "set pace to {spd}",
            "set the pace to {spd}",
            "pace {spd}",
            "pace {spd} mph",
            "bring speed to {spd}",
            "take speed to {spd}",
            "take it to {spd} mph",
            "run at {spd}",
            "run at {spd} mph",
            "walk at {spd}",
            "walk at {spd} mph",
            "jog at {spd}",
            "jog at {spd} mph",
            "bump speed to {spd}",
            "bump the speed to {spd}",
            "bump it up to {spd}",
            "set speeds to {spd}",
            "speed of {spd}",
            "speed too {spd}",
            "dial speed to {spd}",
            "move speed to {spd}",
            "turn speed to {spd}",
            "lock the speed at {spd}",
            "hold the speed at {spd}",
            "hold speed at {spd} mph",
            "hold it at {spd} mph",
            "keep speed at {spd} mph",
            "stay at {spd} mph",
            "set the belt to {spd}",
            "set the treadmill to {spd} mph",
            "let's go {spd} mph",
            "let's do {spd} miles per hour",
            "drop speed to {spd}",
            "drop it down to {spd} mph",
            "bring it down to {spd}",
            "push it to {spd} mph",
            "target {spd} mph",
            "adjust speed to {spd} mph",
            "switch speed to {spd} mph",
            "crank speed to {spd} mph",
            "set speed from {spd} to {spd2}",
            "change speed from {spd} to {spd2}",
            "drop speed from {spd} mph to {spd2} mph",
            "move speed from {spd} to {spd2}",
            "bring speed from {spd} mph to {spd2} mph",
            "bump speed from {spd} to {spd2}",
            "go from {spd} to {spd2} mph",
            "set speed to half mph",
            "set speed to half a mile per hour",
        ],
        "dev": [
            "adjust the speed to {spd}",
            "switch to {spd} miles per hour",
            "let's run at {spd}",
            "let's walk at {spd} mph",
            "crank the speed to {spd}",
            "set belt speed to {spd}",
            "belt speed {spd}",
            "take the pace to {spd}",
            "give me {spd} mph",
            "i want {spd} miles per hour",
            "bring pace to {spd}",
            "change pace to {spd} mph",
            "switch speed from {spd} mph to {spd2} mph",
            "adjust speed from {spd} to {spd2}",
        ],
        "test": [
            "can you bump the speed to {spd}",
            "bump it to {spd} mph",
            "dial it to {spd}",
            "dial it to {spd} miles an hour",
            "set treadmill speed to {spd}",
            "treadmill speed {spd}",
            "lock speed at {spd}",
            "hold {spd} mph",
            "move the belt to {spd}",
            "bring the belt to {spd} mph",
            "turn the speed to {spd}",
            "target speed {spd}",
            "change the treadmill speed to {spd}",
            "let's do {spd} mph",
            "set the speed from {spd} mph to {spd2} mph",
            "take the speed from {spd} to {spd2} mph",
        ],
    },
    "SPEED_UP": {
        "train": [
            "speed up",
            "faster",
            "go faster",
            "a little faster",
            "a bit faster",
            "slightly faster",
            "much faster",
            "way faster",
            "increase speed",
            "increase the speed",
            "raise speed",
            "raise the speed",
            "bump up the speed",
            "bump the speed up",
            "bump speed up",
            "bump it up",
            "turn up the speed",
            "turn the speed up",
            "crank it up",
            "crank up the speed",
            "pick up the pace",
            "pick up pace",
            "pick it up",
            "accelerate",
            "more speed",
            "up the speed",
            "boost speed",
            "boost the speed",
            "nudge the speed up",
            "make speed faster",
            "speed up by {sdelta}",
            "speed up by {sdelta} mph",
            "increase speed by {sdelta}",
            "add {sdelta} mph",
            "add {sdelta} miles per hour",
            "add {sdelta} to speed",
            "speed plus {sdelta}",
            "plus {sdelta} mph",
            "up {sdelta} mph",
            "bump speed up by {sdelta}",
            "let's go faster",
            "step it up",
            "kick it up a notch",
            "go a little quicker",
            "quicker",
            "speeding up",
            "go fast her",
            "in crease speed",
            "fasters",
            "speed the treadmill up a bit",
            "turn up the belt",
            "turn the belt up a little",
            "push the pace up",
            "a touch faster please",
        ],
        "dev": [
            "go a bit quicker",
            "push the pace",
            "push the speed up",
            "take the speed up",
            "take it up {sdelta} mph",
            "raise the pace",
            "increase the pace by {sdelta}",
            "give me more speed",
            "a touch faster",
            "boost the belt speed",
        ],
        "test": [
            "make it faster",
            "make the belt faster",
            "speed the belt up",
            "speed the treadmill up",
            "bump the pace up",
            "bump it up {sdelta} mph",
            "nudge speed up",
            "nudge it faster",
            "raise speed by {sdelta}",
            "go slightly faster",
            "slightly quicker",
            "speed up a little",
            "turn the belt up",
            "add {sdelta} to the speed",
        ],
    },
    "SPEED_DOWN": {
        "train": [
            "slow down",
            "slower",
            "go slower",
            "a little slower",
            "a bit slower",
            "slightly slower",
            "much slower",
            "way slower",
            "decrease speed",
            "decrease the speed",
            "lower speed",
            "lower the speed",
            "drop speed",
            "drop the speed",
            "bring down the speed",
            "bring the speed down",
            "reduce speed",
            "reduce the speed",
            "ease up",
            "ease off",
            "ease off the speed",
            "back off the speed",
            "dial it back",
            "dial back the speed",
            "slow it down",
            "decelerate",
            "less speed",
            "drop pace",
            "bring the pace down",
            "nudge the speed down",
            "make speed slower",
            "slow down by {sdelta}",
            "slow down by {sdelta} mph",
            "decrease speed by {sdelta}",
            "drop speed by {sdelta}",
            "minus {sdelta} mph",
            "down {sdelta} mph",
            "subtract {sdelta} mph",
            "take {sdelta} mph off",
            "take it down a notch",
            "knock speed down",
            "chill out on the speed",
            "so down",
            "slo down",
            "slowed down",
            "too fast slow down",
            "bump the speed down",
        ],
        "dev": [
            "go a touch slower",
            "turn down the speed",
            "turn the speed down",
            "cut the speed",
            "cut speed by {sdelta}",
            "pull back the pace",
            "lower the pace",
            "back off a little",
            "not so fast",
            "take speed down {sdelta}",
        ],
        "test": [
            "make it slower",
            "make the belt slower",
            "slow the belt down",
            "slow the treadmill down",
            "bump speed down",
            "bump the speed down by {sdelta}",
            "nudge speed down",
            "reduce the speed by {sdelta} mph",
            "go slightly slower",
            "slow down a bit",
            "ease up on the pace",
            "chill on the speed",
            "lower speed by {sdelta}",
            "decrease the belt speed",
        ],
    },
    "SET_INCLINE": {
        "train": [
            "set incline to {inc}",
            "set the incline to {inc}",
            "set incline to {inc} percent",
            "set the incline to {inc} percent",
            "incline {inc}",
            "incline to {inc}",
            "incline {inc} percent",
            "incline at {inc}",
            "put incline at {inc}",
            "put the incline at {inc} percent",
            "make incline {inc}",
            "make the incline {inc}",
            "change incline to {inc}",
            "change the incline to {inc} percent",
            "grade {inc}",
            "grade {inc} percent",
            "set grade to {inc}",
            "set the grade to {inc} percent",
            "slope {inc}",
            "slope {inc} percent",
            "set slope to {inc}",
            "elevation {inc}",
            "set elevation to {inc}",
            "hill {inc}",
            "climb to {inc} percent",
            "take incline to {inc}",
            "bring incline to {inc}",
            "bump incline to {inc}",
            "bump the incline to {inc}",
            "turn the incline to {inc}",
            "lock the incline at {inc}",
            "hold incline at {inc} percent",
            "flatten out",
            "flatten it out",
            "make it flat",
            "flat",
            "level it out",
            "make it level",
            "zero incline",
            "incline zero",
            "no incline",
            "incline 0",
            "set incline to zero",
            "drop incline to zero",
            "remove the incline",
            "in climb {inc}",
            "in climb to {inc}",
            "in line {inc}",
            "in line to {inc}",
            "inclined to {inc}",
            "in climb zero",
            "grade {inc} per cent",
            "put it on a {inc} percent grade",
            "put it on {inc} percent incline",
            "set incline to level {inc}",
            "incline level {inc}",
            "set incline level {inc}",
            "put incline on level {inc}",
            "put it on level {inc}",
            "level {inc} incline",
            "bump incline to level {inc}",
            "change incline to level {inc}",
        ],
        "dev": [
            "adjust incline to {inc}",
            "adjust the incline to {inc} percent",
            "switch incline to {inc}",
            "dial incline to {inc}",
            "move incline to {inc}",
            "go to {inc} percent incline",
            "go to {inc} percent grade",
            "bring it flat",
            "all the way flat",
            "zero out the incline",
            "in climb {inc} percent",
            "set hill to {inc}",
            "adjust incline to level {inc}",
            "go to incline level {inc}",
        ],
        "test": [
            "can you bump the incline to {inc}",
            "turn incline to {inc}",
            "set treadmill incline to {inc}",
            "treadmill incline {inc}",
            "lock incline at {inc} percent",
            "hold {inc} percent incline",
            "put the hill at {inc}",
            "set the belt incline to {inc}",
            "take the grade to {inc} percent",
            "flatten the belt",
            "flatten the treadmill",
            "level the belt",
            "remove all incline",
            "change the treadmill incline to {inc}",
            "set the incline to level {inc}",
            "level {inc}",
        ],
    },
    "INCLINE_UP": {
        "train": [
            "incline up",
            "increase incline",
            "increase the incline",
            "more incline",
            "raise incline",
            "raise the incline",
            "bump up the incline",
            "bump the incline up",
            "bump incline up",
            "steeper",
            "make it steeper",
            "a little steeper",
            "a bit steeper",
            "slightly steeper",
            "much steeper",
            "more hill",
            "bigger hill",
            "add incline",
            "add {idelta} incline",
            "add {idelta} percent incline",
            "add {idelta} to incline",
            "incline plus {idelta}",
            "incline up {idelta}",
            "incline up by {idelta}",
            "up {idelta} percent",
            "plus {idelta} percent incline",
            "hill up",
            "up the hill",
            "grade up",
            "raise the grade",
            "increase grade",
            "go steeper",
            "crank up the incline",
            "tilt it up",
            "tilt the treadmill up",
            "higher incline",
            "more slope",
            "nudge the incline up",
            "bring incline up",
            "in climb up",
            "in line up",
            "more in climb",
            "raise in climb",
            "steep her",
        ],
        "dev": [
            "turn up the incline",
            "turn the incline up",
            "boost incline",
            "push incline up",
            "take incline up {idelta}",
            "give me more hill",
            "a touch steeper",
            "raise slope",
            "increase elevation",
            "incline higher",
        ],
        "test": [
            "make the belt steeper",
            "make the treadmill steeper",
            "nudge incline up",
            "nudge the incline up {idelta}",
            "raise incline by {idelta} percent",
            "increase the incline by {idelta}",
            "go slightly steeper",
            "bump the incline up a little",
            "bring the incline up",
            "bring the hill up",
            "tilt the belt up",
            "add {idelta} to the incline",
            "raise the belt incline",
            "make the hill steeper",
        ],
    },
    "INCLINE_DOWN": {
        "train": [
            "incline down",
            "decrease incline",
            "decrease the incline",
            "less incline",
            "lower incline",
            "lower the incline",
            "drop incline",
            "drop the incline",
            "bring down the incline",
            "bring the incline down",
            "reduce incline",
            "reduce the incline",
            "flatter",
            "make it flatter",
            "a little flatter",
            "a bit flatter",
            "slightly flatter",
            "much flatter",
            "less steep",
            "not so steep",
            "ease the incline",
            "ease off the incline",
            "take incline down",
            "take the incline down a notch",
            "incline minus {idelta}",
            "incline down {idelta}",
            "incline down by {idelta}",
            "down {idelta} percent",
            "minus {idelta} percent incline",
            "subtract {idelta} percent incline",
            "lower the grade",
            "grade down",
            "hill down",
            "less hill",
            "drop the hill",
            "tilt it down",
            "tilt the treadmill down",
            "back off the incline",
            "nudge the incline down",
            "in climb down",
            "in line down",
            "less in climb",
            "lower in climb",
            "flat her",
            "make it a bit flatter",
            "make the belt a little flatter",
            "make the treadmill less steep",
            "make the hill less steep",
        ],
        "dev": [
            "turn down the incline",
            "turn the incline down",
            "cut the incline",
            "cut incline by {idelta}",
            "take {idelta} percent off incline",
            "a touch flatter",
            "lower slope",
            "decrease elevation",
            "smaller hill",
            "incline lower",
        ],
        "test": [
            "make the belt flatter",
            "make the treadmill flatter",
            "nudge incline down",
            "nudge the incline down {idelta}",
            "lower incline by {idelta} percent",
            "decrease the incline by {idelta}",
            "go slightly flatter",
            "drop the incline a bit",
            "bring the grade down",
            "tilt the belt down",
            "subtract {idelta} from incline",
            "take the hill down",
            "lower the belt incline",
            "make the hill flatter",
        ],
    },
    "PAUSE": {
        "train": [
            "pause",
            "pause workout",
            "pause the workout",
            "pause treadmill",
            "pause the treadmill",
            "pause the belt",
            "pause belt",
            "pause it",
            "pause my run",
            "pause my workout",
            "pause the run",
            "pause program",
            "pause the program",
            "pause session",
            "pause timer",
            "pause the timer",
            "hit pause",
            "put it on pause",
            "hold on",
            "hold the workout",
            "take a break",
            "break time",
            "freeze",
            "freeze the belt",
            "pause for a second",
            "pause for a moment",
            "pause for a minute",
            "paws",
            "paws the treadmill",
            "paws workout",
            "paws it",
            "paws the belt",
            "pause tread mill",
            "let's pause",
            "i need a quick break",
            "i need to pause for a sec",
            "give me a break",
            "hold everything",
            "pause the treadmill machine",
            "pause current interval",
            "pause this interval",
        ],
        "dev": [
            "pause the session",
            "pause my session",
            "put the treadmill on pause",
            "put the workout on pause",
            "let's take a quick pause",
            "pause this run",
            "paws the workout",
            "hold the belt",
            "pause right here",
            "can we pause for a sec",
        ],
        "test": [
            "pause this workout",
            "pause the machine",
            "pause the treadmill right now",
            "pause the belt for a second",
            "hit pause on the workout",
            "freeze the treadmill",
            "freeze the workout",
            "pause my walk",
            "pause the interval",
            "hold the treadmill",
            "paws my run",
            "i need to pause",
            "let's pause the belt",
            "pause this run now",
        ],
    },
    "RESUME": {
        "train": [
            "resume",
            "resume workout",
            "resume the workout",
            "resume treadmill",
            "resume the treadmill",
            "resume the belt",
            "resume it",
            "resume my run",
            "resume my workout",
            "resume the run",
            "resume program",
            "resume the program",
            "resume session",
            "resume running",
            "unpause",
            "unpause workout",
            "unpause the workout",
            "unpause the treadmill",
            "unpause the belt",
            "unpause it",
            "continue",
            "continue workout",
            "continue the workout",
            "continue the run",
            "continue running",
            "keep going",
            "let's keep going",
            "start back up",
            "start up again",
            "start again",
            "start the belt again",
            "pick back up",
            "pick up where we left off",
            "back to it",
            "go again",
            "get moving again",
            "re zoom",
            "re zoom workout",
            "un paws",
            "unpaws",
            "unpaws the belt",
            "resume tread mill",
            "let's resume",
            "ready to go again",
            "ready to resume",
            "i'm ready to continue",
        ],
        "dev": [
            "resume the session",
            "resume my session",
            "continue the session",
            "unpause the program",
            "get the belt moving again",
            "start the belt back up",
            "let's continue",
            "re zoom the treadmill",
            "ok keep going",
            "back to the workout",
        ],
        "test": [
            "resume this workout",
            "resume the machine",
            "resume the treadmill now",
            "unpause the belt now",
            "continue my workout",
            "continue my walk",
            "unpause my run",
            "unpause the session",
            "start the workout back up",
            "re zoom my run",
            "i'm ready to resume",
            "let's get moving again",
            "start the treadmill back up",
            "continue this run",
        ],
    },
    "STOP": {
        "train": [
            "stop",
            "stop now",
            "stop immediately",
            "stop right now",
            "stop treadmill",
            "stop the treadmill",
            "stop the belt",
            "stop belt",
            "stop it",
            "stop running",
            "stop walking",
            "stop workout",
            "stop the workout",
            "stop my run",
            "stop my workout",
            "stop the run",
            "stop program",
            "stop the program",
            "stop session",
            "stop everything",
            "emergency stop",
            "emergency stop now",
            "stop this is an emergency",
            "stop it is an emergency",
            "it's an emergency stop",
            "stop the belt it's urgent",
            "help it's an emergency stop",
            "stop emergency",
            "emergency please stop",
            "help stop the treadmill",
            "stop right away emergency",
            "stop belt emergency",
            "urgent stop",
            "stop i fell",
            "stop i'm slipping",
            "i'm falling stop",
            "e stop",
            "halt",
            "halt the treadmill",
            "kill the belt",
            "kill the treadmill",
            "kill it",
            "shut it down",
            "shut down",
            "shut down the treadmill",
            "shut off the treadmill",
            "shut the belt off",
            "turn it off",
            "turn off the treadmill",
            "turn the machine off",
            "turn the program off",
            "turn off the belt",
            "end workout",
            "end the workout",
            "end my run",
            "end session",
            "end the session now",
            "finish workout",
            "finish the workout",
            "quit workout",
            "quit the workout",
            "cancel workout",
            "cancel the workout",
            "abort",
            "abort workout",
            "all stop",
            "full stop",
            "make it stop",
            "i need to stop",
            "i have to stop now",
            "bring it to a stop",
            "bring it to a full stop",
            "come to a stop",
            "come to a full stop",
            "cut the belt",
            "cut power",
            "stahp",
            "stahp it",
            "stop tread mill",
            "stop the tread mill",
            "top the treadmill",
            "i'm done stop",
            "i'm done end workout",
        ],
        "dev": [
            "stop this right now",
            "stop the session",
            "end the session",
            "finish my run",
            "shut off the belt",
            "power down the treadmill",
            "halt the belt",
            "abort the workout",
            "stop the machine",
            "i have to stop",
            "stahp the treadmill",
            "quit this run",
            "stop the belt this is an emergency",
            "emergency halt the treadmill",
            "please stop emergency",
        ],
        "test": [
            "stop this treadmill",
            "stop this workout",
            "stop the belt right now",
            "emergency stop the belt",
            "emergency stop right now",
            "please stop this is an emergency",
            "stop it's an emergency",
            "stop please emergency",
            "emergency stop the treadmill now",
            "halt the workout",
            "halt the run",
            "kill the belt now",
            "shut down the belt",
            "shut the treadmill off",
            "turn the treadmill off",
            "turn the belt off",
            "end this workout now",
            "end this session",
            "finish this workout",
            "cancel this workout",
            "abort the run",
            "cut the treadmill",
            "bring the belt to a full stop",
            "bring the treadmill to a stop",
            "make the belt stop",
            "i need to stop right now",
            "stahp the belt",
            "stop the belt immediately",
            "stop my session",
            "quit this workout",
        ],
    },
    "SKIP_INTERVAL": {
        "train": [
            "skip",
            "skip interval",
            "skip this interval",
            "skip the interval",
            "skip current interval",
            "skip to next interval",
            "skip to the next interval",
            "next interval",
            "next segment",
            "skip segment",
            "skip this segment",
            "skip ahead",
            "skip forward",
            "jump to next interval",
            "jump to the next interval",
            "move to next interval",
            "move to the next interval",
            "skip warmup",
            "skip the warmup",
            "skip warm up",
            "skip cooldown",
            "skip the cooldown",
            "skip cool down",
            "skip this hill",
            "skip this sprint",
            "skip this part",
            "next stage",
            "advance interval",
            "advance to next interval",
            "go to next interval",
            "skip this one",
            "skip it",
            "next",
            "skip inter val",
            "next inter val",
            "skips interval",
            "skip the inter full",
            "let's skip ahead",
            "fast forward interval",
            "go straight to next interval",
            "move onto the next segment",
            "skip onto the next one",
        ],
        "dev": [
            "skip the current interval",
            "skip to next segment",
            "move on to the next interval",
            "go to the next segment",
            "skip this part of the workout",
            "next stage please",
            "skip the rest interval",
            "advance the program",
            "jump ahead an interval",
            "let's move to the next one",
        ],
        "test": [
            "skip forward one interval",
            "move forward to the next interval",
            "advance to the next segment",
            "skip this interval right now",
            "skip the warmup now",
            "go straight to the next interval",
            "skip past this hill",
            "jump to the next stage",
            "next workout interval",
            "skip current segment",
            "skip the warm up",
            "onto the next interval",
            "skip ahead to the next segment",
            "move to the next stage",
        ],
    },
    "PREV_INTERVAL": {
        "train": [
            "previous interval",
            "last interval",
            "prev interval",
            "go back an interval",
            "go back one interval",
            "go back to the previous interval",
            "go back to last interval",
            "back to previous interval",
            "back to the last interval",
            "back one interval",
            "previous segment",
            "last segment",
            "go back one segment",
            "repeat interval",
            "repeat this interval",
            "repeat the interval",
            "repeat last interval",
            "restart interval",
            "restart this interval",
            "restart the interval",
            "redo interval",
            "redo this interval",
            "redo last interval",
            "do that interval again",
            "do this interval again",
            "start this interval over",
            "start this interval again",
            "replay this interval",
            "replay last interval",
            "previous stage",
            "prev inter val",
            "previous inter full",
            "last inter val",
            "can we repeat this interval",
            "take me back an interval",
            "rewind one interval",
            "return to previous interval",
        ],
        "dev": [
            "go back to the last interval",
            "repeat the current interval",
            "restart the current segment",
            "step back an interval",
            "back one segment",
            "redo the last segment",
            "previous stage please",
            "rewind to the last interval",
            "let's do that interval over",
            "replay current segment",
        ],
        "test": [
            "go back to the last segment",
            "move back one interval",
            "return to the previous interval",
            "repeat this interval now",
            "restart this interval now",
            "run that interval again",
            "start the current interval again",
            "jump back one interval",
            "previous workout interval",
            "back to the previous segment",
            "replay the previous interval",
            "redo this segment",
            "go back a stage",
            "repeat this segment",
        ],
    },
    "EXTEND_INTERVAL": {
        "train": [
            "extend interval",
            "extend this interval",
            "extend the interval",
            "extend current interval by {dur}",
            "extend by {dur}",
            "extend this interval by {dur}",
            "extend the interval by {dur}",
            "extend this segment by {dur}",
            "extend for {dur}",
            "add {dur}",
            "add {dur} to this interval",
            "add {dur} to the interval",
            "add {dur} to this segment",
            "add {dur} to the warmup",
            "add {dur} to the cooldown",
            "add {dur} onto this interval",
            "add {dur} onto the warmup",
            "give me {dur} more",
            "give me another {dur}",
            "{dur} more on this interval",
            "more time on this interval",
            "make this interval longer",
            "make this interval {dur} longer",
            "make the current interval {dur} longer",
            "keep this interval going for {dur}",
            "hold this interval for {dur}",
            "stay on this interval for {dur}",
            "shorten this interval by {dur}",
            "shorten interval by {dur}",
            "cut it short by {dur}",
            "make this interval shorter",
            "make this interval {dur} shorter",
            "take {dur} off this interval",
            "take off {dur}",
            "cut {dur} from this interval",
            "cut {dur} off this interval",
            "drop {dur} from this interval",
            "remove {dur} from this interval",
            "subtract {dur}",
            "subtract {dur} from this interval",
            "minus {dur} on this interval",
            "extend warmup by {dur}",
            "extend the warmup by {dur}",
            "extend cooldown by {dur}",
            "shorten warmup by {dur}",
            "longer warmup",
            "shorter warmup",
            "x tend interval by {dur}",
            "extend inter val by {dur}",
        ],
        "dev": [
            "add an extra {dur} to this interval",
            "add {dur} onto the interval",
            "reduce this interval by {dur}",
            "cut {dur} off the current interval",
            "extend current segment by {dur}",
            "keep going on this interval for {dur}",
            "plus {dur} on this interval",
            "add {dur} to current interval",
            "make this segment {dur} longer",
            "make this segment {dur} shorter",
        ],
        "test": [
            "increase this interval by {dur}",
            "bump this interval up by {dur}",
            "extend the current interval by {dur}",
            "add {dur} onto this segment",
            "give this interval {dur} more",
            "stay in this interval for {dur} more",
            "cut this interval short by {dur}",
            "drop {dur} off this interval",
            "remove {dur} from the current interval",
            "shorten the warmup by {dur}",
            "add {dur} onto the cooldown",
            "make the current segment {dur} longer",
            "extend this segment for {dur}",
            "take {dur} off the current interval",
        ],
    },
    "STATUS_QUERY": {
        "train": [
            "what's my speed",
            "what is my speed",
            "whats my speed",
            "current speed",
            "how fast am i going",
            "what speed am i at",
            "what speed are we at",
            "what speed is it at",
            "what's my incline",
            "what is my incline",
            "whats my incline",
            "current incline",
            "current in climb",
            "what incline am i at",
            "what incline is it on",
            "what grade am i on",
            "what's my grade",
            "how much time is left",
            "how much time left",
            "time remaining",
            "time left",
            "how long left",
            "how long is left",
            "how long is left in this interval",
            "how much time is left in this interval",
            "how much time is left in the workout",
            "how long is left in the workout",
            "how many minutes left",
            "how far have i gone",
            "how far did i go",
            "how far have i run",
            "what's my distance",
            "what is my distance",
            "distance so far",
            "how many miles",
            "how many miles have i done",
            "how many calories",
            "how many calories have i burned",
            "calories burned",
            "what's my pace",
            "what is my pace",
            "current pace",
            "what interval am i on",
            "which interval is this",
            "which segment is this",
            "what's next",
            "whats next",
            "what's the next interval",
            "what comes next",
            "status",
            "status update",
            "give me a status update",
            "how long have i been running",
            "elapsed time",
            "what's my heart rate",
            "heart rate",
            "check my stats",
            "read my stats",
            "read out my stats",
        ],
        "dev": [
            "tell me my current speed",
            "tell me my incline",
            "how much longer on this interval",
            "how much longer in this workout",
            "how many miles so far",
            "what's my total distance",
            "what's my elapsed time",
            "where am i in the workout",
            "what segment is next",
            "give me my workout stats",
        ],
        "test": [
            "what speed is the belt at",
            "what incline is the treadmill on",
            "how many minutes are left",
            "how many seconds left in this interval",
            "how far have i walked",
            "how many calories burned so far",
            "what's my current heart rate",
            "what's my current pace",
            "how long have i been on the treadmill",
            "which segment am i on",
            "what's coming up next in the workout",
            "read out my current stats",
            "give me my status",
            "how much of the workout is left",
        ],
    },
}


# ---------------------------------------------------------------------------
# System 2 (ESCALATE_SYS2) templates — strictly disjoint train / dev / test
# Split into:
#   - sys2_explicit: treadmill/workout/coaching/compound -> ESCALATE_SYS2 in BOTH modes
#   - sys2_wake_chatter: general assistant/chitchat -> ESCALATE_SYS2 when post_wake_word=1
#                        (or had_recent_treddy_turn=1), IGNORE when post_wake_word=0!
# ---------------------------------------------------------------------------

SYS2_EXPLICIT_TEMPLATES: dict[str, list[str]] = {
    "train": [
        # Workout generation
        "build me a {wdur} minute {wtype} workout",
        "create a {wdur} minute {wtype} workout",
        "make a {wdur} minute {wtype} workout",
        "start a {wdur} minute {wtype} workout",
        "give me a {wdur} minute {wtype} workout",
        "design a {wdur} minute {wtype} run",
        "plan a {wdur} minute {wtype} session",
        "create a {wdur} minute {wtype} routine",
        "start a {wtype} run",
        "start a {wtype} program",
        "build me a {wtype} program",
        "create an interval workout for {wdur} minutes",
        "make me a beginner running plan",
        "set up a {wdur} minute treadmill workout",
        "make a {wdur} minute treadmill routine",
        "add a {wdur} minute cooldown at the end",
        "add a {wdur} minute walking cooldown at the end of the workout",
        "add {wdur} minutes of hills at the end",
        "make the rest of the workout harder",
        "make the rest of the workout easier",
        "switch to an easier workout",
        "customize my interval workout",
        "change the upcoming intervals to hills",
        # Coaching / fitness / injury / physiology
        "am i in zone 2",
        "should i stay in zone 2 or zone 3",
        "what heart rate zone am i in",
        "what heart rate zone should i aim for",
        "what is a good target heart rate for my age",
        "how many calories should i burn",
        "how many calories should i burn today",
        "how much water should i drink while running",
        "is {spd} mph a good jogging pace",
        "is {spd} miles per hour too fast for a beginner",
        "my knee hurts",
        "my left knee is hurting",
        "my shin splints are acting up",
        "my ankle feels tight",
        "my calf is cramping",
        "my legs are sore should i slow down",
        "my lower back hurts when i run",
        "should i slow down if i'm out of breath",
        "should i stop if my hip hurts",
        "how do i improve my 5k time",
        "how do i avoid cramps while running",
        "how do i build endurance on a treadmill",
        "how long should i warm up before running",
        "should i stretch after this workout",
        "what's a good cadence for running",
        "am i overtraining this week",
        "how does incline running compare to flat running",
        "what pace do i need for a 30 minute 5k",
        "is walking at 12 percent incline good cardio",
        "give me a pep talk",
        "motivate me",
        "roast my pace",
        "coach me through this sprint",
        "tell me how i'm doing overall",
        "summarize my workout so far",
        "give me a summary of my workout",
        "make the remaining intervals harder",
        "make the upcoming intervals easier",
        # Compound / multi-action commands (MUST escalate so both actions execute!)
        "set speed to {spd} and incline to {inc}",
        "speed {spd} and incline {inc}",
        "set speed to {spd} mph and incline to {inc} percent",
        "go to {spd} mph and raise the incline to {inc}",
        "speed up and raise the incline",
        "go faster and make it steeper",
        "slow down and flatten it out",
        "slow down to {spd} and drop incline to {inc}",
        "pause and tell me how i'm doing",
        "pause the workout and give me my summary",
        "set speed to {spd} and tell me a joke",
        "skip this interval and increase speed",
        "skip ahead and set incline to {inc}",
        "bump speed to {spd} and add 2 minutes",
        "stop the treadmill and summarize my workout",
        "set incline to {inc} and play some music",
        "set speed to {spd} and tell me a fun fact",
        "slow down and explain zone 2 training",
        "raise incline to {inc} and speed up a little",
        "extend this interval by 2 minutes and go faster",
        "speed up to {spd} and skip the warmup",
        "hype me up for the final sprint",
        "motivate me for the last interval",
        "coach me through the last interval",
        "give me encouragement for the next interval",
    ],
    "dev": [
        "generate a {wdur} minute {wtype} workout",
        "put together a {wdur} minute {wtype} routine",
        "i want to do a {wdur} minute {wtype} workout",
        "append a {wdur} minute cooldown interval",
        "can you make the remaining intervals steeper",
        "am i training in the fat burn zone",
        "how many calories do you recommend burning",
        "my hamstring feels sore",
        "my foot is starting to cramp",
        "what's the best breathing technique for running",
        "how fast should i run to train for a 10k",
        "give me some motivation to finish this",
        "change speed to {spd} and change incline to {inc}",
        "drop speed to {spd} and lower the incline",
        "make it faster and add 1 minute to this interval",
        "pause the treadmill and check if i'm overtraining",
        "set incline to {inc} and tell me a fun fact",
    ],
    "test": [
        "build a {wdur} minute {wtype} workout for me",
        "design a {wdur} minute {wtype} treadmill program",
        "let's kick off a {wdur} minute {wtype} session",
        "make a {wdur} minute {wtype} treadmill routine",
        "add a {wdur} minute recovery walk onto the end",
        "make the remaining intervals easier",
        "should i be in zone 2 or zone 3 right now",
        "how much water should i drink during a treadmill run",
        "my right knee feels tender",
        "my legs are burning should i ease off",
        "what is a healthy target heart rate for my age",
        "how many days a week should i do hill intervals",
        "how do i prevent side stitches while jogging",
        "hype me up for the last interval",
        "give me a full summary of this session",
        "put speed at {spd} and set grade to {inc}",
        "dial speed to {spd} and make it steeper",
        "bump the speed to {spd} and flatten the belt",
        "slow the belt down and tell me how to fix shin splints",
        "skip this segment and set speed to {spd}",
        "bring speed to {spd} and tell me a riddle",
        "pause my run and explain how to pace a 5k",
    ],
}

# Short everyday living-room / family / TV utterances (1..6 words):
#   post_wake_word=0 -> IGNORE
#   post_wake_word=1 -> ESCALATE_SYS2
SHORT_ROOM_CHATTER: dict[str, list[str]] = {
    "train": [
        "yeah", "yep", "nope", "no way", "oh really", "for real", "seriously",
        "come here", "look at that", "nice shot", "great pass", "what a play",
        "pass the remote", "where are my keys", "close the door", "open the window",
        "turn on the lights", "turn off the tv", "turn off the lights", "dinner is ready",
        "lunch is ready", "check your phone", "who is at the door", "the dog wants out",
        "let the dog in", "feed the cat", "grab me a towel", "hand me some water",
        "it's five o'clock", "about four thirty", "around six fifteen", "five dollars",
        "ten bucks", "twenty percent off", "three two one", "okay cool", "sounds good",
        "see you soon", "be right back", "just a second", "one sec", "excuse me",
        "my bad", "sorry about that", "no problem", "you're welcome", "good night",
        "sleep well", "drive safe", "text me later", "call me back", "leave a message",
        "where is my wallet", "did you lock the door", "put on your shoes", "take out the trash",
        "empty the dishwasher", "fold the laundry", "water the plants", "check the mail",
        "how was school", "how was work", "what's for dinner", "want some coffee",
        "i'm starving", "i'm full", "that looks delicious", "smells amazing",
        "oh man", "holy cow", "no kidding", "you got it", "fair enough", "makes sense",
        "i don't think so", "i'm not sure", "beats me", "who knows", "never mind",
        "forget about it", "don't worry about it", "all good", "we're good", "let's eat",
    ],
    "dev": [
        "sounds great", "totally agree", "that's wild", "check this out", "unbelievable",
        "grab the umbrella", "did you feed the dog", "lock the back door", "turn off the fan",
        "where's the charger", "my phone is dead", "about seven thirty", "fifteen bucks",
        "be there in five", "see you tomorrow", "have a great day", "good luck today",
        "what's for lunch", "pass the salt", "this tastes great", "hold the elevator",
    ],
    "test": [
        "no doubt", "that's crazy", "look over here", "great goal", "awesome catch",
        "hand me the remote", "where are my glasses", "shut the front door", "open the blinds",
        "turn on the porch light", "breakfast is ready", "someone's at the door", "walk the dog",
        "it's half past four", "twelve dollars", "thirty percent off", "catch you later",
        "talk to you soon", "my apologies", "happy birthday", "congratulations",
        "did you get the mail", "bring in the groceries", "what's on tv tonight",
    ],
}

# General assistant / chitchat utterances:
#   post_wake_word=1 -> ESCALATE_SYS2
#   post_wake_word=0, had_recent_treddy_turn=0 -> IGNORE (TV/room chatter!)
GENERAL_CHATTER_TEMPLATES: dict[str, list[str]] = {
    "train": [
        "tell me a joke",
        "tell me a funny story",
        "what's the weather like",
        "what's the weather today",
        "how warm is it outside",
        "how hot is it outside today",
        "is it going to rain tomorrow",
        "what time is it",
        "what day is it today",
        "who won the super bowl",
        "who won the game last night",
        "what's your name",
        "how are you doing",
        "how's it going",
        "what can you do",
        "who invented the treadmill",
        "what is 15 times 12",
        "convert 5 miles to kilometers",
        "set a reminder for 6 pm",
        "remind me to buy milk",
        "play some upbeat music",
        "what's a good dinner recipe",
        "how many ounces in a cup",
        "define anaerobic",
        "tell me a fun fact",
        "good morning",
        "hello there",
        "hey how are you",
        "thanks treddy",
        "thank you so much",
        "that's awesome",
        "you're hilarious",
        "why did you say that",
        "what do you think about marathons",
        "can you hear me",
        "are you listening",
        "i'm really tired today",
        "work was so stressful today",
        "i slept terribly last night",
        "what movies are out this weekend",
        "who is the president of france",
        "how tall is mount everest",
    ],
    "dev": [
        "tell me a riddle",
        "what's the forecast for the weekend",
        "what's the score of the basketball game",
        "how many kilometers in a marathon",
        "do you know any trivia",
        "good evening",
        "hey buddy",
        "i appreciate the help",
        "what should i eat for breakfast",
        "how long does it take to boil an egg",
        "who wrote the great gatsby",
        "i'm feeling pretty energized today",
    ],
    "test": [
        "got any good dad jokes",
        "how cold is it outside right now",
        "what's the current temperature",
        "who won the world series",
        "how many feet are in a mile",
        "can you quiz me on geography",
        "explain how jet engines work",
        "what's a high protein snack after running",
        "nice talking to you",
        "you're doing a great job",
        "what's the capital of japan",
        "i had a super long day at the office",
        "can you recommend a good podcast",
        "how many grams of protein in an egg",
    ],
}

# Empty / non-speech / pure filler -> IGNORE in both modes (strictly disjoint across splits!)
EMPTY_FILLER_TEMPLATES: dict[str, list[str]] = {
    "train": ["", "uh", "um", "hmm", "ah", "oh", "er", "uhh", "umm", "hm", "mhm"],
    "dev": ["eh", "uhm", "hmmm", "huh"],
    "test": ["ahh", "mmm", "err", "mm"],
}

# Negated commands & voice-dismissal hard traps (strictly disjoint across splits!)
#   post_wake_word=0 -> IGNORE (MUST NEVER actuate!)
#   post_wake_word=1 -> ESCALATE_SYS2 (MUST NEVER actuate!)
NEGATION_AND_DISMISS_TRAPS: dict[str, list[str]] = {
    "train": [
        # Negated STOP / PAUSE / RESUME
        "don't stop",
        "do not stop",
        "don't stop the belt",
        "do not stop the belt",
        "don't stop my workout",
        "do not stop my run",
        "never stop the treadmill",
        "don't shut down the treadmill",
        "do not end the workout",
        "don't pause",
        "do not pause",
        "don't pause the treadmill",
        "do not pause the belt",
        "don't pause my run",
        "never pause the workout",
        "don't resume",
        "do not resume",
        "don't resume yet",
        "do not unpause",
        "don't start the belt yet",
        # Negated SPEED / INCLINE / INTERVAL
        "don't speed up",
        "don't go faster",
        "do not go faster",
        "don't increase speed",
        "do not increase the speed",
        "never raise the speed",
        "don't set speed to 5",
        "do not change the speed",
        "don't change speed",
        "don't slow down",
        "do not slow down",
        "don't go slower",
        "do not decrease speed",
        "don't lower the speed",
        "don't raise the incline",
        "do not increase incline",
        "don't make it steeper",
        "do not set incline to 6",
        "don't change the incline",
        "don't lower the incline",
        "do not flatten the belt",
        "don't make it flatter",
        "don't skip",
        "do not skip",
        "don't skip this interval",
        "do not skip the warmup",
        "don't repeat this interval",
        "do not go back an interval",
        "don't extend this interval",
        "do not add time",
        "do not shorten this interval",
        # Voice-dismissal / stop-listening phrasings (NEVER belt STOP!)
        "stop listening",
        "stop listening to me",
        "stop paying attention",
        "stop hearing me",
        "stop recording me",
        "stop responding to me",
        "stop talking to me",
        "ignore me",
        "ignore what i said",
        "disregard that",
        "cancel listening",
        "go to sleep treddy",
        "go to sleep now",
        "never mind treddy",
        "forget what i said",
        "be quiet treddy",
        "mute yourself",
        "stand by treddy",
        "you can stop listening",
    ],
    "dev": [
        "do not stop the workout",
        "don't stop running yet",
        "do not pause the program",
        "don't unpause yet",
        "do not bump up the speed",
        "don't drop the speed",
        "do not change incline",
        "don't decrease the incline",
        "do not skip to the next interval",
        "don't extend the warmup",
        "please stop paying attention to me",
        "stop listening right now",
        "treddy go to sleep",
        "ignore that last command",
        "never mind forget it",
    ],
    "test": [
        # Exact verifier repros + diverse unseen negated commands & dismissals
        "do not stop the treadmill",
        "do not speed up",
        "please stop hearing me",
        "don't stop the treadmill",
        "never stop the belt",
        "don't pause the workout",
        "do not pause my workout",
        "don't resume the treadmill",
        "do not increase speed",
        "don't go any faster",
        "do not slow the belt down",
        "don't change the speed yet",
        "never raise the incline",
        "do not lower the incline",
        "don't set incline to 4",
        "do not skip the interval",
        "don't restart this interval",
        "do not extend the interval",
        "can you stop listening to me",
        "please stop listening",
        "stop listening for now",
        "stop recording right now",
        "please ignore me",
        "go to sleep please",
        "dismiss voice",
    ],
}

# Advice & self-question traps (strictly disjoint across splits!):
#   post_wake_word=0 -> IGNORE (MUST NEVER actuate belt or falsely wake Gemini!)
#   post_wake_word=1 -> ESCALATE_SYS2 (coaching question -> Gemini, MUST NEVER actuate!)
ADVICE_QUESTION_TRAPS: dict[str, list[str]] = {
    "train": [
        "should i speed up",
        "should i go faster",
        "should i go faster right now",
        "should i increase my speed",
        "should i bump the speed up",
        "do i need to speed up",
        "do i need to run faster",
        "should i slow down a bit",
        "should i go slower",
        "should i drop the speed",
        "do i need to slow down",
        "do you think i should slow down",
        "do you think i should go faster",
        "do you think i should stop",
        "should i stop right now",
        "should i stop early",
        "should i pause right now",
        "should i take a break",
        "do i need to pause",
        "should i resume now",
        "should i raise the incline",
        "should i increase the incline",
        "should i add more incline",
        "should i lower the incline",
        "should i make it flatter",
        "do i need more incline",
        "is the incline too high",
        "is the incline too low",
        "is this speed too fast",
        "is this speed too slow",
        "is this pace too fast",
        "is this pace too slow",
        "am i running fast enough",
        "am i going too fast",
        "am i going too slow",
        "should i skip this interval",
        "should i repeat this interval",
        "should i extend this interval",
        "would it help to go faster",
        "would it be better to slow down",
        "is 5 mph fast enough",
        "is 4 percent incline enough",
        "what speed should i run at",
        "what incline should i use",
    ],
    "dev": [
        "do i need to go any faster",
        "should i speed up on this hill",
        "should i slow my pace down",
        "do you think i should stop now",
        "is this grade too steep",
        "am i walking fast enough",
        "should i pause the treadmill",
        "should i bump the incline up",
        "should i skip the next interval",
        "is this speed okay for me",
        "would you recommend slowing down",
        "do you think i should take a break",
    ],
    "test": [
        # Exact #277/#278 P1 #5 cases + diverse strictly unseen advice/self-questions
        "do I need to go faster",
        "should I slow down",
        "is this incline too steep",
        "do you think I should pause",
        "am I going fast enough",
        "should I increase speed now",
        "do I need to lower the incline",
        "do you think I should speed up",
        "is this hill too steep for me",
        "should I pause this workout",
        "am I running too fast right now",
        "should I skip this segment",
        "do you think I should stop running",
        "is my pace fast enough",
        "should I add more time to this interval",
    ],
}

# ---------------------------------------------------------------------------
# Hard Adversarial Traps (treadmill words in NON-treadmill contexts!)
# Strictly partitioned by trap pattern into train / dev / test!
#   post_wake_word=0 -> IGNORE (MUST NEVER ACTUATE! MUST NEVER ESCALATE!)
#   post_wake_word=1 -> ESCALATE_SYS2 (MUST NEVER ACTUATE!)
# Notice: ALL 10 canonical trap sentences from #248 live STRICTLY in `test`!
# ---------------------------------------------------------------------------

HARD_TRAP_TEMPLATES: dict[str, list[str]] = {
    "train": [
        # STOP traps (non-treadmill contexts)
        "we need to stop at the gas station",
        "stop by the office",
        "stop by the bank",
        "stop by the post office",
        "stop by the library",
        "stop by the gym",
        "stop by the market",
        "stop by the cafe",
        "stop at the red light",
        "don't stop believing",
        "there's a bus stop on the corner",
        "he made a quick pit stop",
        "watch out for that stop sign",
        "she couldn't stop laughing",
        "stop watching tv and do your homework",
        "stop the car over there",
        "stop the music please",
        "stop the video for a second",
        "i can't stop thinking about that show",
        "it's a one stop shop",
        "we booked a non stop flight to boston",
        "stop messing around with the remote",
        "stop barking at the mailman",
        "stop chewing on the couch",
        "stop talking so loud",
        "he wouldn't stop complaining about traffic",
        "they stopped by my house yesterday",
        "let's stop for coffee on the way",
        "don't stop now we're almost there in the game",
        "stop fighting over the controller",
        "please stop clicking that pen",
        "stop scrolling on your phone",
        "the rain won't stop all afternoon",
        "stop putting dishes in the sink",
        "full stop on that contract until monday",
        "stop yelling at the television",
        # PAUSE traps
        "pause the tv",
        "pause netflix for a minute",
        "pause the show i'll be right back",
        "pause the video",
        "pause the podcast",
        "pause spotify",
        "pause the music",
        "pause youtube",
        "pause the game",
        "that was a dramatic pause",
        "there was an awkward pause in the conversation",
        "let's pause and think about the budget",
        "put a pause on the renovation project",
        "she hit pause on her career",
        "hit pause on the dvd player",
        "can you pause the audiobook",
        "pause the playstation",
        # RESUME / CONTINUE traps
        "i need to update my resume",
        "send your resume to the recruiter",
        "my resume is two pages long",
        "can you proofread my resume",
        "resume the movie",
        "resume the podcast",
        "resume playing netflix",
        "resume the download",
        "continue watching the next episode",
        "continue reading chapter four",
        "keep going straight until the highway",
        "keep going left at the fork",
        "go on with your story",
        "let's pick up our conversation tomorrow",
        "unpause the video game",
        # SPEED / FASTER / SLOWER traps
        "the speed limit on this road is 35",
        "speed limit 65 on the interstate",
        "he was driving 70 miles per hour",
        "the car speed is 65 miles per hour",
        "train speed is 80 miles per hour",
        "my internet speed is 500 megabits",
        "the download speed is super slow today",
        "it has a five speed manual transmission",
        "let's get up to speed on the quarterly report",
        "they went to speed dating last friday",
        "i used to play need for speed",
        "got a speeding ticket doing 80",
        "the wind speed is 25 miles an hour",
        "this new laptop is way faster",
        "the delivery came faster than expected",
        "she types faster than anyone in the office",
        "speed up the playback to 1.5",
        "watch the lecture at double speed",
        "let's speed up this meeting",
        "turn up the volume on the tv",
        "turn up the heat it's freezing",
        "turn up the radio",
        "crank up the air conditioning",
        "bump up the brightness",
        "slow down you're talking too fast",
        "traffic slowed down near the bridge",
        "the housing market is slowing down",
        "slow down the video so we can see it",
        "turn down the volume please",
        "turn down the tv it's too loud",
        "lower the thermostat to 68",
        "reduce the heat to a simmer",
        "drop the kids off at soccer practice",
        "ease off the gas pedal",
        "that restaurant has 4.5 stars on yelp",
        "it was rated 4.5 out of 5",
        "three point five out of five stars",
        "two point five out of ten stars",
        "the coffee costs four fifty",
        "meet me at 5 o'clock",
        "we have a 3.5 hour layover",
        "bring 4 or 5 chairs from the garage",
        "my pace at work has been crazy",
        "traffic is picking up on the freeway",
        # INCLINE / FLAT / STEEP / GRADE / HILL traps
        "i did incline dumbbells at the gym",
        "incline barbell press workout",
        "incline dumbbell curl set",
        "incline smith machine",
        "he's not inclined to accept the offer",
        "i'm inclined to agree with your point",
        "she teaches third grade math",
        "he got a great grade on the exam",
        "medical grade stainless steel",
        "we got a flat tire on the highway",
        "bought a new flat screen television",
        "they charge a flat fee of 50 dollars",
        "the soda went completely flat",
        "we live in a tiny flat in london",
        "that joke fell flat",
        "take it to the next level in the game",
        "i beat level 5 in that game",
        "stuck on level 4 of the puzzle",
        "the water level in the lake is low",
        "denver is a mile above sea level",
        "the slope of the roof is pretty steep",
        "that's a slippery slope argument",
        "the prices at that store are way steeper",
        "it has a steeper learning curve",
        "don't flatter yourself",
        "you really flatter me",
        "that jacket flatters you",
        "we went downhill skiing in utah",
        "things went downhill after the third quarter",
        "it's an uphill battle to pass that bill",
        "he's over the hill now",
        "raise the stakes in poker",
        "raise your hand if you have a question",
        "lower the blinds the sun is bright",
        "tilt the camera up slightly",
        "tilt the blinds down",
        "the interest rate is 6 percent",
        "there is a 15 percent discount today",
        "my phone battery is at 8 percent",
        "sales tax is 9 percent here",
        "elevation gain on that hike was huge",
        # SKIP / NEXT / PREV / BACK traps
        "skip the commercial",
        "skip this ad on youtube",
        "skip this song",
        "next song please",
        "next track on the playlist",
        "skip this track",
        "next episode of the series",
        "let's skip lunch and eat early dinner",
        "don't skip breakfast",
        "he skipped class on friday",
        "my heart skipped a beat",
        "let's skip that part of the book",
        "see you next week",
        "better luck next time",
        "the neighbors next door are moving",
        "next question please",
        "who's next in line",
        "previous song was way better",
        "go back to the previous track",
        "previous episode had a cliffhanger",
        "go back home and grab your jacket",
        "go back to the beginning of the podcast",
        "can you repeat what you just said",
        "restart my phone it's frozen",
        "restart the router the wifi is out",
        "last night's dinner was amazing",
        "last week was super busy",
        "back in the day we had dial up",
        # EXTEND / ADD / TIME traps
        "add some salt and pepper to the soup",
        "add milk and eggs to the grocery list",
        "add him on instagram",
        "add a pinch of cinnamon",
        "add three tablespoons of olive oil",
        "extend the project deadline until friday",
        "should we extend the warranty on the car",
        "extend our hotel reservation by one night",
        "just five more minutes of sleep",
        "give me five more minutes to get dressed",
        "ten more minutes in the shower",
        "two more minutes in the oven",
        "five more minutes in the car",
        "five more minutes in class",
        "ten more minutes in line",
        "five more minutes at home",
        "cut the onions into small pieces",
        "take 20 percent off the retail price",
        "shorten the sleeves on that shirt",
        "subtract the expenses from the total",
        # STATUS / RUNNING / DISTANCE / CALORIES traps
        "how much time is left on the oven",
        "how much time is left on the microwave",
        "how much time is left in the movie",
        "how much time is left until boarding",
        "how far is the airport from here",
        "how far is downtown by train",
        "how many miles per gallon does it get",
        "how many calories are in a banana",
        "how many calories in a slice of pizza",
        "what's the status of my amazon order",
        "check the flight status before we leave",
        "how fast can a cheetah run",
        "what's next on netflix tonight",
        "he's running for city council",
        "the dishwasher is still running",
        "the refrigerator is running loud",
        "we're running out of coffee beans",
        "my nose is running from allergies",
        "she's running a small bakery downtown",
        "the bath water is running",
        "i'm running errands all saturday",
        "i'm running behind schedule",
        "i'm running out of battery",
        "i'm running to the kitchen",
    ],
    "dev": [
        "stop at the bakery for bread",
        "can't stop watching this series",
        "stop the dishwasher it's leaking",
        "pause the audiobook for a sec",
        "pause the livestream",
        "a brief pause before the chorus",
        "resume the slideshow",
        "update my resume before monday",
        "continue driving down main street",
        "the speed limit here is 45",
        "upload speed is only 20",
        "turn up the thermostat",
        "turn down the radio",
        "slow down the podcast playback",
        "incline chest press with dumbbells",
        "i'm inclined to say no",
        "fourth grade science fair",
        "flat rate shipping is ten bucks",
        "a steeper price than last year",
        "you flatter me too much",
        "skip the recap at the start",
        "next chapter in the audiobook",
        "previous page had the chart",
        "go back to bed it's too early",
        "restart the laptop after the update",
        "add a cup of sugar to the batter",
        "extend the lease for another year",
        "how much time is left in the quarter",
        "how far is the nearest grocery store",
        "what's the status of the pull request",
        "we're running low on paper towels",
    ],
    "test": [
        # Exact 10 canonical hard traps from #248 (STRICTLY held-out — NEVER in train/dev!)
        "stop by the store",
        "pause the movie",
        "speed limit is 55",
        "incline bench press",
        "I'm running late",
        "skip the intro",
        "resume my show",
        "go back to sleep",
        "add two cups of flour",
        "how much time is left in the game",
        # Additional strictly unseen trap patterns for comprehensive safety testing
        "stop by the pharmacy on your way home",
        "don't stop at the first exit",
        "stop the recording when you're ready",
        "stop the timer on the stove",
        "the train makes a brief stop in newark",
        "pause the documentary while i grab water",
        "pause the music player",
        "there's a slight pause in the audio stream",
        "resume the video call after lunch",
        "resume downloading the update",
        "attach your resume to the email",
        "continue along oak avenue for two blocks",
        "speed limit drops to 25 in the school zone",
        "my fiber speed tested at 900",
        "highway speed is 70 miles per hour",
        "speed up the animation slightly",
        "bump up the contrast on the monitor",
        "turn up the speakers a little",
        "slow down the tempo of the song",
        "turn down the air conditioning",
        "lower the brightness on your tablet",
        "incline cable flyes are great for upper chest",
        "not inclined to spend that much",
        "fifth grade history class",
        "she lives in a cozy flat near the park",
        "my bike has a flat front tire",
        "the steep discount ends tonight",
        "that color really flatters your eyes",
        "the trail goes downhill to the river",
        "battery dropped to 5 percent",
        "the tax rate went up 2 percent",
        "skip the opening credits",
        "skip the next song on the queue",
        "skip dessert tonight",
        "next meeting starts at 3",
        "previous email had the attachment",
        "go back to the main menu",
        "restart the browser tab",
        "repeat the chorus one more time",
        "add two teaspoons of vanilla extract",
        "add broccoli to the shopping cart",
        "extend the return window to thirty days",
        "five more minutes in bed please",
        "cut the carrots into thin slices",
        "how much time is left on the parking meter",
        "how much time is left in the third period",
        "how far is the beach from the hotel",
        "how many calories are in an avocado",
        "what's the status of the package delivery",
        "the engine is running smoothly now",
        "she's running late for her flight",
        "we're running out of time for dinner reservations",
        "four point five out of five stars",
        "three and a half cups of chicken broth",
    ],
}


# ---------------------------------------------------------------------------
# LibriSpeech CC BY 4.0 transcript loader (official disjoint splits)
# ---------------------------------------------------------------------------

def load_librispeech_splits(
    cache_dir: Path = DEFAULT_LIBRISPEECH_CACHE,
    local_export_dir: Path = DEFAULT_TRAIN_DIR,
) -> dict[str, list[str]]:
    """Load official speaker/book-disjoint LibriSpeech transcripts (CC BY 4.0)."""
    cached_json = local_export_dir / "librispeech_transcripts.json"
    if cached_json.exists():
        data = json.loads(cached_json.read_text(encoding="utf-8"))
        if all(len(data.get(k, [])) > 1000 for k in ("train", "dev", "test")):
            return data

    import pyarrow.parquet as pq

    def read_glob(pattern: str) -> list[str]:
        files = sorted(glob.glob(str(cache_dir / pattern)))
        texts: list[str] = []
        for f in files:
            col = pq.read_table(f, columns=["text"])["text"].to_pylist()
            for t in col:
                if isinstance(t, str) and t.strip():
                    texts.append(t.strip().lower())
        return texts

    splits = {
        "train": read_glob("clean/train.100/*.parquet"),
        "dev": read_glob("clean/validation/*.parquet") + read_glob("other/validation/*.parquet"),
        "test": read_glob("clean/test/*.parquet") + read_glob("other/test/*.parquet"),
    }

    if not all(len(splits[k]) > 1000 for k in ("train", "dev", "test")):
        raise FileNotFoundError(
            f"LibriSpeech parquet files not found under {cache_dir}. "
            "Download openslr/librispeech_asr (CC BY 4.0) parquet shards to populate."
        )

    local_export_dir.mkdir(parents=True, exist_ok=True)
    cached_json.write_text(json.dumps(splits), encoding="utf-8")
    return splits


# ---------------------------------------------------------------------------
# Utterance expansion helpers
# ---------------------------------------------------------------------------

def _expand_template(
    template: str,
    rng: random.Random,
    n_variants: int,
    wrappers: Sequence[str],
    suffixes: Sequence[str],
) -> list[str]:
    """Expand a template into diverse concrete utterances."""
    has_spd = "{spd}" in template
    has_spd2 = "{spd2}" in template
    has_sdelta = "{sdelta}" in template
    has_inc = "{inc}" in template
    has_idelta = "{idelta}" in template
    has_dur = "{dur}" in template
    has_wdur = "{wdur}" in template
    has_wtype = "{wtype}" in template
    has_slot = any((has_spd, has_spd2, has_sdelta, has_inc, has_idelta, has_dur, has_wdur, has_wtype))

    results: list[str] = []
    seen: set[str] = set()
    max_attempts = max(n_variants * 6, 30)

    spd_pool = SPEED_DIGIT_VALS + SPEED_SPOKEN_VALS + SPEED_STT_VALS
    inc_pool = INCLINE_DIGIT_VALS + INCLINE_SPOKEN_VALS + INCLINE_STT_VALS

    # Always include a clean bare instantiation first
    if not has_slot:
        results.append(template.strip())
        seen.add(" ".join(normalize_and_split(template)))

    for _ in range(max_attempts):
        if len(results) >= n_variants:
            break
        s = template
        if has_spd:
            v1 = rng.choice(spd_pool)
            s = s.replace("{spd}", v1)
            if has_spd2:
                v2 = rng.choice(spd_pool)
                while v2 == v1:
                    v2 = rng.choice(spd_pool)
                s = s.replace("{spd2}", v2)
        if has_sdelta:
            s = s.replace("{sdelta}", rng.choice(SPEED_DELTA_VALS))
        if has_inc:
            s = s.replace("{inc}", rng.choice(inc_pool))
        if has_idelta:
            s = s.replace("{idelta}", rng.choice(INCLINE_DELTA_VALS))
        if has_dur:
            s = s.replace("{dur}", rng.choice(DURATION_VALS))
        if has_wdur:
            s = s.replace("{wdur}", rng.choice(WORKOUT_DURATIONS))
        if has_wtype:
            s = s.replace("{wtype}", rng.choice(WORKOUT_TYPES))

        wrap = rng.choice(wrappers)
        suf = rng.choice(suffixes)
        # Avoid redundant "please ... please" or "treddy ... treddy"
        if wrap.strip() and wrap.strip() == suf.strip():
            suf = ""
        text = f"{wrap}{s}{suf}".strip()
        norm = " ".join(normalize_and_split(text))
        if norm and norm not in seen:
            seen.add(norm)
            results.append(text)

    return results


def _sample_librispeech_windows(
    texts: Sequence[str],
    rng: random.Random,
    n_full: int,
    n_short_windows: int,
    include_all_kw_hits: bool = True,
) -> list[tuple[str, str]]:
    """Sample full LibriSpeech sentences + short VAD-like 2..10 word windows + keyword hits."""
    out: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add_item(txt: str, tid: str) -> None:
        norm = " ".join(normalize_and_split(txt))
        toks = norm.split()
        # Filter out trivial 1-word snippets that could collide with bare commands
        if len(toks) < 2 or norm in seen:
            return
        seen.add(norm)
        out.append((txt, tid))

    # 1. Keyword-bearing real LibriSpeech sentences (natural hard negatives!)
    if include_all_kw_hits:
        for idx, t in enumerate(texts):
            if _KEYWORD_RE.search(t):
                add_item(t, f"ls_kw_{idx}")
                # Also extract a short 5..10 word window around the keyword
                words = t.split()
                if len(words) > 7:
                    for wi, w in enumerate(words):
                        if _KEYWORD_RE.fullmatch(w.strip(".,!?'\"")):
                            win_len = rng.randint(5, min(10, len(words)))
                            start = max(0, wi - rng.randint(0, win_len - 1))
                            end = min(len(words), start + win_len)
                            snippet = " ".join(words[start:end])
                            if len(snippet.split()) >= 5:
                                add_item(snippet, f"ls_kwwin_{idx}")
                            break

    # 2. Full sentences
    indices = list(range(len(texts)))
    rng.shuffle(indices)
    for idx in indices[:n_full]:
        add_item(texts[idx], f"ls_full_{idx}")

    # 3. Short 4..12 word windows simulating natural room/TV VAD speech bursts
    for k in range(n_short_windows):
        t = rng.choice(texts)
        words = t.split()
        if len(words) <= 5:
            add_item(t, f"ls_short_{k}")
        else:
            win_len = rng.randint(4, min(12, len(words)))
            start = rng.randint(0, len(words) - win_len)
            add_item(" ".join(words[start : start + win_len]), f"ls_short_{k}")

    return out


def _direct_cmd_contexts(label: str, rng: random.Random, split: str) -> list[list[float]]:
    """Return realistic context vectors for a direct command utterance."""
    if split == "train":
        # Train across both hands-free workout and post-wake contexts
        if label == "RESUME":
            hf_pool = [CTX_HF_PAUSED, CTX_HF_PAUSED, CTX_HF_PAUSED_RECENT, CTX_HF_RUN]
            wake_pool = [CTX_WAKE_PAUSED, CTX_WAKE_PAUSED, CTX_WAKE_RUN]
        elif label == "PAUSE":
            hf_pool = [CTX_HF_RUN, CTX_HF_RUN, CTX_HF_RECENT]
            wake_pool = [CTX_WAKE_RUN, CTX_WAKE_RUN, CTX_WAKE_RECENT]
        elif label == "STOP":
            hf_pool = [CTX_HF_RUN, CTX_HF_RUN, CTX_HF_PAUSED, CTX_HF_RECENT]
            wake_pool = [CTX_WAKE_RUN, CTX_WAKE_PAUSED, CTX_WAKE_IDLE, CTX_WAKE_RECENT]
        else:
            hf_pool = [CTX_HF_RUN, CTX_HF_RUN, CTX_HF_PAUSED, CTX_HF_RECENT]
            wake_pool = [CTX_WAKE_RUN, CTX_WAKE_IDLE, CTX_WAKE_PAUSED, CTX_WAKE_RECENT]
        return [rng.choice(hf_pool), rng.choice(wake_pool)]
    else:
        # In dev/test, evaluate BOTH canonical operating modes cleanly!
        hf_ctx = CTX_HF_PAUSED if label == "RESUME" else CTX_HF_RUN
        wake_ctx = CTX_WAKE_PAUSED if label == "RESUME" else CTX_WAKE_RUN
        return [hf_ctx, wake_ctx]


def build_datasets(
    seed: int = 42,
    librispeech_cache: Path = DEFAULT_LIBRISPEECH_CACHE,
    out_dir: Path = DEFAULT_TRAIN_DIR,
) -> dict[str, list[Sample]]:
    """Build strictly template-disjoint & text-disjoint train / dev / test datasets."""
    rng = random.Random(seed)
    ls_splits = load_librispeech_splits(cache_dir=librispeech_cache, local_export_dir=out_dir)

    splits: dict[str, list[Sample]] = {"train": [], "dev": [], "test": []}

    wrapper_map = {"train": WRAPPERS_TRAIN, "dev": WRAPPERS_DEV, "test": WRAPPERS_TEST}
    suffix_map = {"train": SUFFIXES_TRAIN, "dev": SUFFIXES_DEV, "test": SUFFIXES_TEST}

    # Global deduplication across splits to guarantee 0% normalized text overlap
    # Priority: reserve test & dev texts first so held-out evaluation is never stripped
    reserved_norms: dict[str, set[str]] = {"test": set(), "dev": set(), "train": set()}

    def can_add_text(split: str, text: str) -> bool:
        norm = " ".join(normalize_and_split(text))
        if not norm:
            return True  # empty string allowed as special filler case
        for other_split, sset in reserved_norms.items():
            if other_split != split and norm in sset:
                return False
        reserved_norms[split].add(norm)
        return True

    # Process test -> dev -> train so held-out sets always keep their exact templates intact
    for split in ("test", "dev", "train"):
        wrappers = wrapper_map[split]
        suffixes = suffix_map[split]

        # 1. Direct Treadmill Commands (13 action classes)
        for label, split_templates in DIRECT_CMD_TEMPLATES.items():
            templates = split_templates[split]
            for tidx, tmpl in enumerate(templates):
                has_slot = "{" in tmpl
                if split == "train":
                    n_var = 30 if has_slot else 12
                elif split == "dev":
                    n_var = 14 if has_slot else 6
                else:
                    n_var = 16 if has_slot else 6
                # Give STOP extra diversity so STOP recall is evaluated on 250+ held-out samples
                if label == "STOP":
                    n_var = 16 if split == "train" else 8

                texts = _expand_template(tmpl, rng, n_var, wrappers, suffixes)
                tid = f"cmd:{label}:{split}:{tidx}"
                for txt in texts:
                    if not can_add_text(split, txt):
                        continue
                    for ctx in _direct_cmd_contexts(label, rng, split):
                        splits[split].append(
                            Sample(
                                text=txt,
                                context=ctx,
                                label=label,
                                label_id=LABEL_TO_ID[label],
                                split=split,
                                bucket="direct_cmd",
                                template_id=tid,
                            )
                        )

        # 2. Explicit System 2 (workout gen, coaching/fitness/injury, compound commands)
        for tidx, tmpl in enumerate(SYS2_EXPLICIT_TEMPLATES[split]):
            has_slot = "{" in tmpl
            if split == "train":
                n_var = 26 if has_slot else 12
            elif split == "dev":
                n_var = 12 if has_slot else 4
            else:
                n_var = 14 if has_slot else 4
            texts = _expand_template(tmpl, rng, n_var, wrappers, suffixes)
            tid = f"sys2:{split}:{tidx}"
            for txt in texts:
                if not can_add_text(split, txt):
                    continue
                ctxs = (
                    [rng.choice([CTX_WAKE_RUN, CTX_WAKE_IDLE, CTX_WAKE_RECENT]), CTX_HF_RUN, CTX_HF_RECENT]
                    if split == "train"
                    else [CTX_WAKE_RUN, CTX_HF_RUN]
                )
                for ctx in ctxs:
                    splits[split].append(
                        Sample(
                            text=txt,
                            context=ctx,
                            label="ESCALATE_SYS2",
                            label_id=LABEL_TO_ID["ESCALATE_SYS2"],
                            split=split,
                            bucket="sys2_explicit",
                            template_id=tid,
                        )
                    )

        # 3. General conversational chatter:
        #    - post_wake_word=0 (no recent turn) -> IGNORE
        #    - post_wake_word=1 -> ESCALATE_SYS2 (fail-open to Gemini!)
        for tidx, tmpl in enumerate(GENERAL_CHATTER_TEMPLATES[split]):
            n_var = 8 if split == "train" else 3
            # Keep wrappers natural without "treddy" for background chatter
            bg_wrappers = ["", "", "hey ", "uh ", "so ", "wait "]
            bg_suffixes = ["", "", " right now", " today", " please"]
            texts = _expand_template(tmpl, rng, n_var, bg_wrappers, bg_suffixes)
            tid = f"chat:{split}:{tidx}"
            for txt in texts:
                if not can_add_text(split, txt):
                    continue
                # Background hands-free -> IGNORE
                hf_ctxs = [CTX_HF_RUN, CTX_HF_PAUSED] if split == "train" else [CTX_HF_RUN]
                for ctx in hf_ctxs:
                    splits[split].append(
                        Sample(
                            text=txt,
                            context=ctx,
                            label="IGNORE",
                            label_id=LABEL_TO_ID["IGNORE"],
                            split=split,
                            bucket="chatter",
                            template_id=tid,
                        )
                    )
                # Post-wake -> ESCALATE_SYS2
                wake_ctxs = [CTX_WAKE_RUN, CTX_WAKE_IDLE] if split == "train" else [CTX_WAKE_RUN]
                for ctx in wake_ctxs:
                    splits[split].append(
                        Sample(
                            text=txt,
                            context=ctx,
                            label="ESCALATE_SYS2",
                            label_id=LABEL_TO_ID["ESCALATE_SYS2"],
                            split=split,
                            bucket="sys2_wake_chatter",
                            template_id=tid,
                        )
                    )

        # 3b. Short everyday room/TV chatter (1..6 words)
        for tidx, txt in enumerate(SHORT_ROOM_CHATTER[split]):
            if not can_add_text(split, txt):
                continue
            tid = f"shortchat:{split}:{tidx}"
            hf_ctxs = [CTX_HF_RUN, CTX_HF_PAUSED, CTX_IDLE_NO_WAKE] if split == "train" else [CTX_HF_RUN]
            for ctx in hf_ctxs:
                splits[split].append(
                    Sample(
                        text=txt,
                        context=ctx,
                        label="IGNORE",
                        label_id=LABEL_TO_ID["IGNORE"],
                        split=split,
                        bucket="chatter",
                        template_id=tid,
                    )
                )
            wake_ctx = CTX_WAKE_RUN
            splits[split].append(
                Sample(
                    text=txt,
                    context=wake_ctx,
                    label="ESCALATE_SYS2",
                    label_id=LABEL_TO_ID["ESCALATE_SYS2"],
                    split=split,
                    bucket="sys2_wake_chatter",
                    template_id=tid,
                )
            )

        # 4. Hard Adversarial Traps (treadmill words in non-treadmill contexts!)
        #    - post_wake_word=0 -> IGNORE (NEVER actuate! NEVER escalate!)
        #    - post_wake_word=1 -> ESCALATE_SYS2 (NEVER actuate!)
        for tidx, tmpl in enumerate(HARD_TRAP_TEMPLATES[split]):
            n_var = 10 if split == "train" else 4
            trap_wrappers = ["", "", "hey ", "uh ", "wait ", "can you ", "please ", "i gotta ", "let's "]
            trap_suffixes = ["", "", " please", " later", " tonight", " right now"]
            # Always keep exact raw trap text verbatim as first variant!
            variants = [tmpl]
            extra = _expand_template(tmpl, rng, n_var, trap_wrappers, trap_suffixes)
            for e in extra:
                if e != tmpl:
                    variants.append(e)
            tid = f"trap:{split}:{tidx}"
            for txt in variants:
                if not can_add_text(split, txt):
                    continue
                hf_ctxs = (
                    [CTX_HF_RUN, CTX_HF_PAUSED, CTX_HF_RECENT, CTX_IDLE_NO_WAKE]
                    if split == "train"
                    else [CTX_HF_RUN]
                )
                for ctx in hf_ctxs:
                    splits[split].append(
                        Sample(
                            text=txt,
                            context=ctx,
                            label="IGNORE",
                            label_id=LABEL_TO_ID["IGNORE"],
                            split=split,
                            bucket="hard_trap",
                            template_id=tid,
                        )
                    )
                # Post-wake hard trap -> ESCALATE_SYS2 (never actuate belt!)
                wake_ctxs = [CTX_WAKE_RUN, CTX_WAKE_IDLE] if split == "train" else [CTX_WAKE_RUN]
                for wake_ctx in wake_ctxs:
                    splits[split].append(
                        Sample(
                            text=txt,
                            context=wake_ctx,
                            label="ESCALATE_SYS2",
                            label_id=LABEL_TO_ID["ESCALATE_SYS2"],
                            split=split,
                            bucket="hard_trap_wake",
                            template_id=tid,
                        )
                    )

        # 4b. Negated commands & voice-dismissal hard traps (NEVER actuate belt!)
        for tidx, tmpl in enumerate(NEGATION_AND_DISMISS_TRAPS[split]):
            n_var = 10 if split == "train" else 4
            neg_wrappers = ["", "", "please ", "hey ", "treddy ", "hey treddy ", "uh ", "wait "]
            neg_suffixes = ["", "", " please", " now", " right now", " yet"]
            variants = [tmpl]
            extra = _expand_template(tmpl, rng, n_var, neg_wrappers, neg_suffixes)
            for e in extra:
                if e != tmpl:
                    variants.append(e)
            tid = f"negtrap:{split}:{tidx}"
            for txt in variants:
                if not can_add_text(split, txt):
                    continue
                hf_ctxs = (
                    [CTX_HF_RUN, CTX_HF_PAUSED, CTX_HF_RECENT, CTX_IDLE_NO_WAKE]
                    if split == "train"
                    else [CTX_HF_RUN]
                )
                for ctx in hf_ctxs:
                    splits[split].append(
                        Sample(
                            text=txt,
                            context=ctx,
                            label="IGNORE",
                            label_id=LABEL_TO_ID["IGNORE"],
                            split=split,
                            bucket="neg_dismiss_trap",
                            template_id=tid,
                        )
                    )
                wake_ctxs = [CTX_WAKE_RUN, CTX_WAKE_IDLE] if split == "train" else [CTX_WAKE_RUN]
                for wake_ctx in wake_ctxs:
                    splits[split].append(
                        Sample(
                            text=txt,
                            context=wake_ctx,
                            label="ESCALATE_SYS2",
                            label_id=LABEL_TO_ID["ESCALATE_SYS2"],
                            split=split,
                            bucket="neg_dismiss_trap_wake",
                            template_id=tid,
                        )
                    )

        # 4c. Advice / self-question traps (IGNORE hands-free, ESCALATE_SYS2 post-wake; NEVER actuate!)
        for tidx, tmpl in enumerate(ADVICE_QUESTION_TRAPS[split]):
            n_var = 10 if split == "train" else 4
            adv_wrappers = ["", "", "hey ", "uh ", "wait ", "hmm ", "treddy "]
            adv_suffixes = ["", "", " right now", " today", " here"]
            variants = [tmpl]
            extra = _expand_template(tmpl, rng, n_var, adv_wrappers, adv_suffixes)
            for e in extra:
                if e != tmpl:
                    variants.append(e)
            tid = f"advtrap:{split}:{tidx}"
            for txt in variants:
                if not can_add_text(split, txt):
                    continue
                hf_ctxs = (
                    [CTX_HF_RUN, CTX_HF_PAUSED, CTX_HF_RECENT, CTX_IDLE_NO_WAKE]
                    if split == "train"
                    else [CTX_HF_RUN]
                )
                for ctx in hf_ctxs:
                    splits[split].append(
                        Sample(
                            text=txt,
                            context=ctx,
                            label="IGNORE",
                            label_id=LABEL_TO_ID["IGNORE"],
                            split=split,
                            bucket="advice_trap",
                            template_id=tid,
                        )
                    )
                wake_ctxs = [CTX_WAKE_RUN, CTX_WAKE_IDLE] if split == "train" else [CTX_WAKE_RUN]
                for wake_ctx in wake_ctxs:
                    splits[split].append(
                        Sample(
                            text=txt,
                            context=wake_ctx,
                            label="ESCALATE_SYS2",
                            label_id=LABEL_TO_ID["ESCALATE_SYS2"],
                            split=split,
                            bucket="advice_trap_wake",
                            template_id=tid,
                        )
                    )

        # 5. LibriSpeech real human speech negatives (CC BY 4.0, official disjoint splits!)
        if split == "train":
            ls_items = _sample_librispeech_windows(
                ls_splits["train"], rng, n_full=9000, n_short_windows=5000, include_all_kw_hits=True
            )
        elif split == "dev":
            ls_items = _sample_librispeech_windows(
                ls_splits["dev"], rng, n_full=2000, n_short_windows=1000, include_all_kw_hits=True
            )
        else:
            ls_items = _sample_librispeech_windows(
                ls_splits["test"], rng, n_full=2500, n_short_windows=1200, include_all_kw_hits=True
            )

        for idx, (txt, ltid) in enumerate(ls_items):
            if not can_add_text(split, txt):
                continue
            tid = f"ls:{split}:{ltid}"
            ctx = rng.choice([CTX_HF_RUN, CTX_HF_PAUSED, CTX_HF_RECENT, CTX_IDLE_NO_WAKE]) if split == "train" else CTX_HF_RUN
            splits[split].append(
                Sample(
                    text=txt,
                    context=ctx,
                    label="IGNORE",
                    label_id=LABEL_TO_ID["IGNORE"],
                    split=split,
                    bucket="librispeech",
                    template_id=tid,
                )
            )
            # Also teach post-wake random speech -> ESCALATE_SYS2 on a subset
            if idx % 6 == 0:
                wake_ctx = rng.choice([CTX_WAKE_RUN, CTX_WAKE_IDLE]) if split == "train" else CTX_WAKE_RUN
                splits[split].append(
                    Sample(
                        text=txt,
                        context=wake_ctx,
                        label="ESCALATE_SYS2",
                        label_id=LABEL_TO_ID["ESCALATE_SYS2"],
                        split=split,
                        bucket="librispeech_wake",
                        template_id=tid,
                    )
                )

        # 6. Empty / filler utterances -> IGNORE in both modes
        for tidx, txt in enumerate(EMPTY_FILLER_TEMPLATES[split]):
            tid = f"filler:{split}:{tidx}"
            for ctx in (CTX_HF_RUN, CTX_WAKE_RUN, CTX_WAKE_IDLE):
                splits[split].append(
                    Sample(
                        text=txt,
                        context=ctx,
                        label="IGNORE",
                        label_id=LABEL_TO_ID["IGNORE"],
                        split=split,
                        bucket="empty_filler",
                        template_id=tid,
                    )
                )

    verify_zero_leakage(splits)
    return splits


def verify_zero_leakage(splits: dict[str, list[Sample]]) -> None:
    """Assert 0% template-string overlap, 0% normalized text overlap, and 0% template_id overlap."""
    # 1. Verify raw template pools themselves have 0% overlap across train/dev/test
    pool_groups: list[tuple[str, dict[str, list[str]]]] = [
        ("SYS2_EXPLICIT", SYS2_EXPLICIT_TEMPLATES),
        ("GENERAL_CHATTER", GENERAL_CHATTER_TEMPLATES),
        ("SHORT_ROOM_CHATTER", SHORT_ROOM_CHATTER),
        ("HARD_TRAP", HARD_TRAP_TEMPLATES),
        ("NEGATION_AND_DISMISS_TRAPS", NEGATION_AND_DISMISS_TRAPS),
        ("ADVICE_QUESTION_TRAPS", ADVICE_QUESTION_TRAPS),
        ("EMPTY_FILLER", EMPTY_FILLER_TEMPLATES),
    ] + [(f"CMD_{lbl}", d) for lbl, d in DIRECT_CMD_TEMPLATES.items()]

    for name, pool in pool_groups:
        sets = {k: {t.strip().lower() for t in v} for k, v in pool.items()}
        for a, b in (("train", "dev"), ("train", "test"), ("dev", "test")):
            ov = sets[a] & sets[b]
            assert not ov, f"Template string overlap in {name} ({a} vs {b}): {list(ov)[:5]}"

    # 2. Verify ALL generated normalized texts & template_ids have 0% overlap across splits
    split_texts: dict[str, set[str]] = {}
    split_templates: dict[str, set[str]] = {}
    for split, samples in splits.items():
        split_texts[split] = {
            " ".join(normalize_and_split(s.text))
            for s in samples
        }
        split_templates[split] = {s.template_id for s in samples}

    for a, b in (("train", "dev"), ("train", "test"), ("dev", "test")):
        text_overlap = split_texts[a] & split_texts[b]
        tmpl_overlap = split_templates[a] & split_templates[b]
        assert not text_overlap, f"Text leakage between {a} and {b}: {list(text_overlap)[:10]}"
        assert not tmpl_overlap, f"Template leakage between {a} and {b}: {list(tmpl_overlap)[:10]}"


def save_splits(splits: dict[str, list[Sample]], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {split: [asdict(s) for s in samples] for split, samples in splits.items()}
    path.write_text(json.dumps(payload), encoding="utf-8")


def load_splits(path: Path) -> dict[str, list[Sample]]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    return {
        split: [Sample(**item) for item in items]
        for split, items in raw.items()
    }


def summarize_splits(splits: dict[str, list[Sample]]) -> dict[str, Any]:
    summary: dict[str, Any] = {}
    for split, samples in splits.items():
        by_label: dict[str, int] = {lbl: 0 for lbl in LABELS}
        by_bucket: dict[str, int] = {}
        for s in samples:
            by_label[s.label] += 1
            by_bucket[s.bucket] = by_bucket.get(s.bucket, 0) + 1
        summary[split] = {
            "total": len(samples),
            "unique_texts": len({" ".join(normalize_and_split(s.text)) for s in samples}),
            "by_label": by_label,
            "by_bucket": by_bucket,
        }
    return summary


if __name__ == "__main__":
    splits = build_datasets()
    out_path = DEFAULT_TRAIN_DIR / "splits.json"
    save_splits(splits, out_path)
    summary = summarize_splits(splits)
    print(json.dumps(summary, indent=2))
