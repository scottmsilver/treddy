#!/usr/bin/env python3
"""Production-audited build, length sweep, fab export, read-only JLCPCB quote,
and 3D renders for Option A (``hardware/pareto/results/pogo_g6k_prod/``):

- Stackup: 4-layer 1-side Economic PCBA (``1.6 mm``, ``JLC04161H-7628``, LeadFree HASL,
  Top-only BOM assembly; ultra-narrow ``W = 16.2 mm`` inline stick with dead-centered
  ``J1/J2`` RJ45 jacks at ``Y = 8.10 mm = W / 2`` -> ``19.60 mm`` outer enclosure width).
- MCU: ``ESP32-S3FN8`` (``C2913196``, 8 MB Flash, 0 MB PSRAM) on Espressif
  ``QFN-56-1EP_7x7mm_P0.4mm_EP4x4mm`` (closing Fable 5.2 ``H1``) with ``3x3`` GND thermal vias.
- Relay: ``G6K-2F-Y-TR DC5`` (``C47190``) DPDT mechanical relay with ``TPS70950DBVR``
  (``C96028``) dual-cutoff 5 V LDO, ``MMBT3904WT1G`` (``C58011`` SOT-323), ``SD05C-01FTG``
  (``C118264``), and Rev E ``1 kHz`` / ``100 ms`` liveness charge pump
  (``R35=510R, C22=100nF, D8=LBAT54SWT1G C12741 SOT-323, C23=1uF, R34=100k, Q3=AO3400A``).
- Programming: ``TC2030-IDC-NL`` Tag-Connect pogo pads on ``B.Cu`` (zero B.Cu BOM parts);
  fully sealed enclosure with ``main:firmware/`` BLE-only ``ONLY=hw`` + BLE OTA.
- 100% compatible with stock ``main`` firmware (all 11 ``pins.rs`` GPIOs match,
  ``VBUS_PRESENT_N`` pulled HIGH via ``R30=10k`` so USB reads detached).

Usage:
  /usr/bin/python3 hardware/pareto/build_pogo_g6k_real.py --verify-bom
  /usr/bin/python3 hardware/pareto/build_pogo_g6k_real.py --sweep --render --scale-only
  /usr/bin/python3 hardware/pareto/build_pogo_g6k_real.py --build --length 48.0 --render --scale-only
  /home/ssilver/development/camoufox-play/.venv/bin/python hardware/pareto/build_pogo_g6k_real.py --quote
"""

from __future__ import annotations

import argparse
import asyncio
from concurrent.futures import ProcessPoolExecutor, as_completed
import csv
from dataclasses import asdict
from datetime import datetime, timezone
import io
import json
import math
import multiprocessing as mp
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
import zipfile

PARETO_DIR = Path(__file__).resolve().parent
REPO_ROOT = PARETO_DIR.parents[1]
PROD_DIR = PARETO_DIR / "results" / "pogo_g6k_prod"
FAB_DIR = PROD_DIR / "fab"
RENDERS_DIR = PROD_DIR / "renders"
ARTIFACT_DIR = Path(
    "/home/ssilver/.gemini/antigravity-cli/brain/e8aac1f0-f419-4954-b676-eb08bfe51c56"
)
TREDDY_I_STEP = REPO_ROOT / "hardware" / "TreddyI" / "kicad" / "3d" / "MJ56881-B011.step"
LIVE_QUOTE_JSON = PROD_DIR / "live_quote.json"
BOM_AUDIT_JSON = PROD_DIR / "bom_audit.json"
ELECTRICAL_AUDIT_JSON = PROD_DIR / "electrical_audit.json"

ZIP_TIMESTAMP = (1980, 1, 1, 0, 0, 0)
BOM_HEADER = ["Comment", "Designator", "Footprint", "LCSC Part #", "JLC class", "Qty"]
CPL_HEADER = ["Designator", "Val", "Package", "Mid X", "Mid Y", "Rotation", "Layer"]

BOARD_W = 16.2
SWEEP_CANDIDATES: tuple[tuple[float, float], ...] = (
    (72.5, 16.2),
    (73.0, 16.2),
    (73.5, 16.2),
)
VARIANT_ID = "qfn_s3_g6k_pogo_4l_prod"

PROD_ROTATION_OFFSET_DEG: dict[str, float] = {
    "C2913196": 0.0,     # ESP32-S3FN8 QFN-56 (verify on live JLC 2D preview)
    "C47190": 270.0,     # G6K-2F-Y-TR DC5 DPDT relay (TreddyI verified)
    "C96028": 180.0,     # TPS70950DBVR SOT-23-5 (TreddyI verified)
    "C20526": 180.0,     # MMBT3904 SOT-23 (fallback)
    "C58011": 180.0,     # Q1 MMBT3904WT1G SC-70/SOT-323 (verify on live JLC 2D preview)
    "C20917": 180.0,     # Q3 AO3400A SOT-23 (TreddyI verified)
    "C118264": 0.0,      # D4 SD05C-01FTG SOD-323 bidirectional TVS
    "C47546": 180.0,     # BAT54S SOT-23 (fallback)
    "C12741": 180.0,     # D8 LBAT54SWT1G SOT-323 (verify on live JLC 2D preview)
    "C456135": 270.0,    # U6 74LVC2G08DC,125 VSSOP-8 (TreddyI verified)
    "C88039": 180.0,     # U7 SN74LVC1G126DCKR SC-70-5 (TreddyI verified)
    "C33002": 270.0,     # U4 TPS3700DDCR SOT-23-6 (TreddyI verified)
    "C719833": 0.0,      # D1 SS34FA SOD-123FL
    "C97005": 0.0,       # L1 WPN201610H2R2MT 0806
    "C8678": 0.0,        # D1 SS34 SMA (fallback)
    "C726899": 0.0,      # D3 SMF10A SOD-123F
    "C49318369": 0.0,    # F1 1206L075/24V PTC
    "C2290": 0.0,        # LED1 KT-0603W
    "C2286": 0.0,        # LED2 KT-0603R
    "C7420784": 0.0,     # X1 S201640M9PF10PPM 2016-4P ±10 ppm 9 pF
    "C1547": 0.0,        # C30/C31 12pF 0402 C0G Basic
    "C17430588": 0.0,    # J4 Johanson 2450AT18A0100001E (FEED=-X, NC=+X verified on EasyEDA)
    "C127629": 0.0,      # J4 RFANT3216120A5T 1206 (fallback)
}
PROD_POSITION_OFFSET_MM: dict[str, tuple[float, float]] = {}

PAIR_ATTRACTIONS: list[tuple[str, str, str, str, float]] = [
    ("U1", "4", "R13", "2", 8.0),
    ("U1", "20", "C8", "1", 6.0),
    ("D1", "1", "D3", "1", 12.0),
    ("U4", "5", "C_U4", "1", 26.0),
    ("U4", "3", "C18", "1", 28.0),
    ("U4", "3", "R17", "2", 18.0),
    ("U4", "3", "R18", "1", 18.0),
    ("U4", "3", "R33", "1", 14.0),
    ("U4", "4", "C19", "1", 26.0),
    ("U4", "4", "R19", "2", 18.0),
    ("U4", "4", "R20", "1", 18.0),
    ("U5", "1", "C_U5", "1", 14.0),
    ("U5", "5", "C16", "1", 14.0),
    ("U6", "8", "C20", "1", 26.0),
    ("U7", "5", "C21", "1", 26.0),
    ("U2", "7", "C7", "1", 10.0),
    ("U1", "4", "C10", "1", 12.0),
    ("K1", "1", "D4", "1", 12.0),
    ("K1", "8", "D4", "2", 12.0),
    ("K1", "8", "Q1", "3", 10.0),
    ("Q1", "1", "R9", "2", 8.0),
    ("Q1", "1", "R10", "1", 8.0),
    ("Q1", "2", "Q3", "3", 12.0),
    ("U6", "7", "U5", "3", 8.0),
    ("U6", "7", "R9", "1", 8.0),
    ("U6", "6", "U4", "1", 8.0),
    ("U6", "3", "U7", "1", 8.0),
    ("U7", "4", "R6", "1", 8.0),
    ("R35", "2", "C22", "1", 16.0),
    ("C22", "2", "D8", "3", 18.0),
    ("D8", "2", "C23", "1", 20.0),
    ("C23", "1", "Q3", "1", 22.0),
    ("R34", "1", "Q3", "1", 22.0),
]


def layout_for_dims(board_l: float, board_w: float) -> tuple[
    dict[str, tuple[float, float, float, str]],
    list[tuple[float, float, float, float]],
    list[tuple[float, float, float, float]],
    list[tuple[float, float, float, float]],
    list[tuple[float, float, float, float]],
    list[tuple[float, float, float, float]],
]:
    """Return pinned parts, RF keepouts, SA keepouts, notrack, match KO, and TP keepouts for ``board_l x board_w``."""
    if board_w <= 18.5:
        # Option 2: Ultra-narrow centered-jack inline stick (dead-centered RJ45s at Y = W/2)
        # Layout: [J1] [K1 (N) + B.Cu J_PROG (S)] [Open Center Bay] [Buck Column] [U1+XTAL] [LED1/2 (N) + Open U1 Bay (Mid) + RF/J4 (S)] [J2]
        yc = round(board_w * 0.5, 3)
        dy_extra = round((board_w - 16.2) * 0.5, 3)
        k1_x = 18.75
        j4_x = round(board_l - 14.08, 3)
        j4_y = round(board_w - 1.50, 3)
        rf_step = 1.28
        crf2_x = round(j4_x - 3.05, 3)
        l2_x = round(crf2_x - rf_step, 3)
        crf1_x = round(l2_x - rf_step, 3)
        crf_y = round(board_w - 2.45, 3)
        l2_y = round(board_w - 1.485, 3)
        u1_x = round(crf1_x - 4.42, 3)
        u1_y = round(7.60 + dy_extra * 0.4, 3)
        bx = round(u1_x - 10.85, 3)
        jprog_x = k1_x
        jprog_y = round(board_w - 2.55, 3)

        pinned_parts: dict[str, tuple[float, float, float, str]] = {
            # Dead-centered RJ45 jacks (Y = board_w / 2)
            "J1": (8.02, yc, 270.0, "F"),
            "J2": (round(board_l - 8.02, 3), yc, 90.0, "F"),
            "K1": (k1_x, 5.75, 0.0, "F"),
            # Horizontally aligned North-edge LEDs in NE corner (clearing J2 courtyard L - 11.60 + chimney gap)
            "LED1": (round(board_l - 16.85, 3), 2.20, 90.0, "F"),
            "LED2": (round(board_l - 13.45, 3), 2.20, 90.0, "F"),
            # Corner-spread global top-side fiducials (SW, NW, NE near 0.4mm-pitch U1)
            "FID1": (13.85, round(board_w - 1.40, 3), 0.0, "F"),
            "FID2": (25.10, 1.45, 0.0, "F"),
            "FID3": (round(board_l - 19.20, 3), 1.45, 0.0, "F"),
            # ESP32-S3FN8 (EP4x4) + West C_VDDSPI1/2 + tight U1 decoupling + 40 MHz XTAL on F.Cu
            "U1": (u1_x, u1_y, 180.0, "F"),
            "C_VDD_RTC": (round(u1_x + 0.60, 3), round(u1_y - 4.75, 3), 0.0, "F"),
            "C_VDD_CPU": (round(u1_x - 3.10, 3), round(u1_y + 4.80, 3), 0.0, "F"),
            "C_VDD_RF": (round(u1_x + 5.25, 3), round(u1_y + 1.15, 3), 90.0, "F"),
            "C_VDDA": (round(u1_x + 5.25, 3), round(u1_y + 3.20, 3), 90.0, "F"),
            "X1": (round(u1_x + 1.00, 3), round(u1_y + 5.85, 3), 180.0, "F"),
            "C30": (round(u1_x + 3.25, 3), round(u1_y + 5.85, 3), 270.0, "F"),
            "C31": (round(u1_x - 1.25, 3), round(u1_y + 5.85, 3), 90.0, "F"),
            "C_VDDSPI1": (round(u1_x - 5.20, 3), round(u1_y - 2.60, 3), 180.0, "F"),
            "C_VDDSPI2": (round(u1_x - 5.20, 3), round(u1_y - 1.35, 3), 180.0, "F"),
            # Horizontal South-Half Buck Strip (leaves entire North half y < 9.2 mm open for routing!)
            "U2": (bx, round(board_w - 4.45, 3), 0.0, "F"),
            "C15": (round(bx - 2.10, 3), round(board_w - 4.45, 3), 90.0, "F"),
            "C17": (round(bx - 3.35, 3), round(board_w - 4.45, 3), 90.0, "F"),
            "C2": (round(bx - 5.15, 3), round(board_w - 5.05, 3), 90.0, "F"),
            "C1": (round(bx - 3.10, 3), round(board_w - 1.75, 3), 0.0, "F"),
            "C5": (round(bx + 2.10, 3), round(board_w - 4.10, 3), 270.0, "F"),
            "L1": (round(bx + 4.55, 3), round(board_w - 4.35, 3), 0.0, "F"),
            "C6": (round(bx + 3.10, 3), round(board_w - 1.75, 3), 180.0, "F"),
            "R2": (round(bx + 0.80, 3), round(board_w - 6.45, 3), 180.0, "F"),
            "R1": (round(bx + 3.10, 3), round(board_w - 6.45, 3), 180.0, "F"),
            # South-edge Folded-L2 F.Cu 50-ohm RF Pi-match -> J4 (C_RF1 rot=270 North-entry, L2 rot=270, C_RF2 rot=90 South-entry!)
            "C_RF1": (crf1_x, crf_y, 270.0, "F"),
            "L2": (l2_x, l2_y, 270.0, "F"),
            "C_RF2": (crf2_x, crf_y, 90.0, "F"),
            "J4": (j4_x, j4_y, 0.0, "F"),
            # Tag-Connect TC2030-IDC-NL bare pads on B.Cu South of K1
            "J_PROG": (jprog_x, jprog_y, 0.0, "B"),
        }

        # Extend all-layer copper-free antenna window East under J2 (>= 6.5 mm wide per Johanson datasheet!)
        rf_keepout_rects = [(round(j4_x - 2.30, 3), round(board_w - 3.10, 3), round(board_l - 9.85, 3), board_w)]
        foot_keepouts = [
            # Open 8-track F.Cu North expressway above U1 + opposing North/South lid-foot spans
            (round(u1_x - 3.80, 3), 0.0, round(u1_x + 3.80, 3), 2.15),
            (round(u1_x - 0.40, 3), round(board_w - 0.92, 3), round(u1_x + 2.40, 3), board_w),
        ]
        sa_extra_keepouts = rf_keepout_rects + foot_keepouts + [
            (round(crf1_x - 0.65, 3), round(crf_y - 0.55, 3), round(crf2_x + 0.65, 3), board_w),
            # Protect F.Cu vertical RF_ANT drop (U1.1 -> C_RF1.1) and West VDD_SPI escape
            (round(u1_x + 3.65, 3), round(u1_y + 2.15, 3), round(u1_x + 4.65, 3), round(crf_y + 0.50, 3)),
            (round(u1_x - 5.30, 3), round(u1_y - 3.15, 3), round(u1_x - 3.40, 3), round(u1_y - 0.80, 3)),
        ]
        rf_fcu_notrack_rects = [(round(j4_x - 0.65, 3), round(board_w - 3.10, 3), round(board_l - 9.85, 3), board_w)]
        # Autoroute-only F.Cu fences blocking foreign signal routing under L1 (0.70mm gap) and between RF Pi-match pads
        l1_cx, l1_cy = round(bx + 4.55, 3), round(board_w - 4.35, 3)
        rf_match_fcu_ko: list[tuple[float, float, float, float]] = [
            (round(l1_cx - 0.15, 3), round(l1_cy - 0.80, 3), round(l1_cx + 0.15, 3), round(l1_cy + 0.80, 3)),
            (round(l2_x + 0.54, 3), round(crf_y - 0.35, 3), round(crf2_x - 0.54, 3), round(crf_y + 1.05, 3)),
            (round(crf2_x + 0.54, 3), round(crf_y + 0.90, 3), round(j4_x - 1.85, 3), board_w),
        ]
        tp_keepouts = foot_keepouts + [
            (round(u1_x - 4.40, 3), round(u1_y - 4.40, 3), round(u1_x + 4.40, 3), round(u1_y + 4.40, 3)),
            (round(jprog_x - 3.80, 3), round(jprog_y - 2.30, 3), round(jprog_x + 3.80, 3), board_w),
            (round(j4_x - 2.55, 3), round(board_w - 3.40, 3), round(j4_x + 2.55, 3), board_w),
        ]
        return pinned_parts, rf_keepout_rects, sa_extra_keepouts, rf_fcu_notrack_rects, rf_match_fcu_ko, tp_keepouts

    u1_x = round(board_l - 19.20, 3) if board_l <= 48.0 else round(board_l - 20.00, 3)
    u1_y = 11.40 if board_w <= 22.0 else 12.10
    j4_x = round(board_l - 3.30, 3)
    j4_y = round(board_w - 1.65, 3)
    k1_x = 18.20 if board_l <= 48.0 else 18.80
    bx = 17.60 if board_l < 50.0 else 18.60
    crf1_x = round(u1_x + 5.30, 3)
    crf_y = round(board_w - 2.80, 3)
    l2_x = round(j4_x - 6.00, 3)
    l2_y = round(board_w - 1.75, 3)
    crf2_x = round(j4_x - 4.10, 3)
    jprog_y = round(board_w - 2.40, 3)

    pinned_parts: dict[str, tuple[float, float, float, str]] = {
        # F.Cu off-center J1/J2 (Y = 8.10 mm) opening continuous full-length South corridor
        "J1": (8.02, 8.10, 270.0, "F"),
        "J2": (round(board_l - 8.02, 3), 8.10, 90.0, "F"),
        "K1": (k1_x, 5.65, 0.0, "F"),
        "LED1": (round(u1_x - 2.00, 3), 2.20, 90.0, "F"),
        "LED2": (round(u1_x + 2.00, 3), 2.20, 90.0, "F"),
        # ESP32-S3FN8 (EP4x4) + tight U1 decoupling + VDD_SPI + 40 MHz XTAL on F.Cu
        "U1": (u1_x, u1_y, 180.0, "F"),
        "C_VDD_RTC": (round(u1_x + 0.60, 3), round(u1_y - 5.35, 3), 0.0, "F"),
        "C_VDD_CPU": (round(u1_x - 3.00, 3), round(u1_y + 5.05, 3), 0.0, "F"),
        "C_VDD_RF": (round(u1_x + 5.55, 3), round(u1_y + 1.20, 3), 90.0, "F"),
        "C_VDDA": (round(u1_x + 5.85, 3), round(u1_y + 4.85, 3), 0.0, "F"),
        "X1": (round(u1_x + 1.00, 3), round(u1_y + 6.40, 3), 180.0, "F"),
        "C30": (round(u1_x + 3.20, 3), round(u1_y + 6.40, 3), 270.0, "F"),
        "C31": (round(u1_x - 1.25, 3), round(u1_y + 6.40, 3), 90.0, "F"),
        "C_VDDSPI1": (round(u1_x - 3.40, 3), round(u1_y - 5.35, 3), 270.0, "F"),
        "C_VDDSPI2": (round(u1_x - 2.25, 3), round(u1_y - 5.35, 3), 270.0, "F"),
        # Tight Buck Hot-Loop + FB Divider Island in South-Center corridor (~30 mm from J4 RF)
        "U2": (bx, round(board_w - 4.55, 3), 0.0, "F"),
        "C15": (round(bx - 2.25, 3), round(board_w - 4.45, 3), 90.0, "F"),
        "C2": (round(bx - 4.20, 3), round(board_w - 5.05, 3), 90.0, "F"),
        "C1": (round(bx - 3.10, 3), round(board_w - 1.75, 3), 0.0, "F"),
        "C5": (round(bx + 2.15, 3), round(board_w - 4.05, 3), 270.0, "F"),
        "L1": (round(bx + 4.75, 3), round(board_w - 4.35, 3), 0.0, "F"),
        "C6": (round(bx + 3.10, 3), round(board_w - 1.75, 3), 180.0, "F"),
        "R2": (round(bx + 1.40, 3), round(board_w - 6.90, 3), 180.0, "F"),
        "R1": (round(bx + 3.75, 3), round(board_w - 6.90, 3), 180.0, "F"),
        # Straight F.Cu 50-ohm RF Pi-match -> SE corner J4 (South of J2 Y<=15.74!)
        # rot=90 puts C_RF1.1 / C_RF2.1 on South side, C_RF1.2 / C_RF2.2 GND on North side
        "C_RF1": (crf1_x, crf_y, 90.0, "F"),
        "L2": (l2_x, l2_y, 0.0, "F"),
        "C_RF2": (crf2_x, crf_y, 90.0, "F"),
        "J4": (j4_x, j4_y, 0.0, "F"),
        # Tag-Connect TC2030-IDC-NL bare pads on B.Cu under SW corridor (zero B.Cu BOM parts!)
        "J_PROG": (5.00, jprog_y, 0.0, "B"),
    }

    rf_keepout_rects = [(round(board_l - 6.00, 3), round(board_w - 3.60, 3), board_l, board_w)]
    sa_extra_keepouts = rf_keepout_rects + [
        (round(crf1_x - 1.00, 3), round(crf_y - 1.60, 3), round(crf2_x + 1.00, 3), board_w),
        # Protect F.Cu vertical RF_ANT drop (U1.1 -> C_RF1.1) and VDD_SPI escape (U1.29 -> C_VDDSPI1.1)
        (round(u1_x + 3.65, 3), round(u1_y + 2.15, 3), round(u1_x + 4.85, 3), round(crf_y + 0.50, 3)),
        (round(u1_x - 4.45, 3), round(u1_y - 6.00, 3), round(u1_x - 2.65, 3), round(u1_y - 2.15, 3)),
    ]
    # Keep J4 radiator copper/track-free while allowing J4.1 (center L - 4.75, right edge L - 4.15) entry from West
    rf_fcu_notrack_rects = [(round(board_l - 4.00, 3), round(board_w - 3.60, 3), board_l, board_w)]
    rf_match_fcu_ko: list[tuple[float, float, float, float]] = []
    tp_keepouts = [
        (round(u1_x - 4.40, 3), round(u1_y - 4.40, 3), round(u1_x + 4.40, 3), round(u1_y + 4.40, 3)),
        (1.00, round(jprog_y - 2.40, 3), 9.00, board_w),
        (round(board_l - 6.20, 3), round(board_w - 3.80, 3), board_l, board_w),
    ]
    return pinned_parts, rf_keepout_rects, sa_extra_keepouts, rf_fcu_notrack_rects, rf_match_fcu_ko, tp_keepouts


def layout_for_length(board_l: float, board_w: float = BOARD_W):
    return layout_for_dims(board_l, board_w)


def _patch_variants_build(use_compact_inductor: bool, rj45_lcsc: str | None = None) -> None:
    if str(PARETO_DIR) not in sys.path:
        sys.path.insert(0, str(PARETO_DIR))
    import variants

    if getattr(variants, "_orig_build_variant", None) is None:
        variants._orig_build_variant = variants.build_variant

    def _patched(name: str):
        if name == VARIANT_ID:
            return build_pogo_g6k_prod_design(
                use_compact_inductor=use_compact_inductor,
                rj45_lcsc=rj45_lcsc,
                _raw_builder=variants._orig_build_variant,
            )
        return variants._orig_build_variant(name)

    variants.build_variant = _patched


def build_pogo_g6k_prod_design(
    use_compact_inductor: bool = True,
    rj45_lcsc: str | None = None,
    _raw_builder=None,
):
    """Build DesignData for Option A: 4L 1-side Economic ESP32-S3FN8 (EP4x4) + G6K-2F-Y + B.Cu TC2030."""
    if str(PARETO_DIR) not in sys.path:
        sys.path.insert(0, str(PARETO_DIR))
    import variants
    import qfn_s3_prod_common as qc

    base_fn = _raw_builder or getattr(variants, "_orig_build_variant", None) or variants.build_variant
    base = base_fn("qfn_s3_ssr_pogo_4l")
    comps = {k: tuple(v) for k, v in base.components.items()}
    nets = {k: list(v) for k, v in base.nets.items()}
    nc = list(base.nc)
    dnp = set(base.dnp)

    def _swap(ref: str, value: str, lib: str, fp_name: str, lcsc: str, jlc_class: str, desc: str | None = None):
        old = comps[ref]
        pins = variants._pin_set(lib, fp_name)
        comps[ref] = (
            value, lib, fp_name, lcsc, jlc_class, old[5],
            desc if desc is not None else old[6], pins,
        )

    def _remove(ref: str):
        comps.pop(ref, None)
        for nname in list(nets.keys()):
            nets[nname] = [m for m in nets[nname] if m[0] != ref]
            if not nets[nname]:
                nets.pop(nname, None)
        nc[:] = [m for m in nc if m[0] != ref]

    pins_r0402 = variants._pin_set("Resistor_SMD", "R_0402_1005Metric")
    pins_c0402 = variants._pin_set("Capacitor_SMD", "C_0402_1005Metric")
    pins_c0603 = variants._pin_set("Capacitor_SMD", "C_0603_1608Metric")
    pins_sot23 = variants._pin_set("Package_TO_SOT_SMD", "SOT-23")
    pins_sot23_5 = variants._pin_set("Package_TO_SOT_SMD", "SOT-23-5")
    pins_sod323 = variants._pin_set("Diode_SMD", "D_SOD-323")
    pins_g6k = variants._pin_set("Relay_SMD", "Relay_DPDT_Omron_G6K-2F-Y")

    # 1. Remove PhotoMOS K2 (SSR replacement); restore full Rev E G6K-2F-Y subsystem
    _remove("K2")
    _remove("K1")

    comps["K1"] = ("G6K-2F-Y-TR DC5", "Relay_SMD", "Relay_DPDT_Omron_G6K-2F-Y", "C47190", "Extended", 0.9782, "DPDT 5V relay", pins_g6k)
    comps["U5"] = ("TPS70950DBVR", "Package_TO_SOT_SMD", "SOT-23-5", "C96028", "Extended", 0.6138, "5V 150mA LDO w/ EN", pins_sot23_5)
    comps["C16"] = ("10uF/25V X5R 0603", "Capacitor_SMD", "C_0603_1608Metric", "C96446", "Basic", 0.0409, "U5 5V output cap", pins_c0603)
    comps["C_U5"] = ("100nF", "Capacitor_SMD", "C_0402_1005Metric", "C307331", "Basic", 0.002, "U5 VIN local bypass", pins_c0402)
    comps["D4"] = ("SD05C-01FTG", "Diode_SMD", "D_SOD-323", "C118264", "Extended", 0.1698, "Bidirectional coil TVS clamp", pins_sod323)
    comps["Q1"] = ("MMBT3904", "Package_TO_SOT_SMD", "SOT-23", "C20526", "Basic", 0.0104, "NPN relay coil driver", pins_sot23)
    comps["R9"] = ("510R", "Resistor_SMD", "R_0402_1005Metric", "C25123", "Basic", 0.002, "Q1 base resistor", pins_r0402)
    comps["R10"] = ("10k", "Resistor_SMD", "R_0402_1005Metric", "C25744", "Basic", 0.001, "Q1 base pull-down", pins_r0402)
    comps["R24"] = ("10k", "Resistor_SMD", "R_0402_1005Metric", "C25744", "Basic", 0.001, "RELAY_GATE pull-down", pins_r0402)
    comps["R25"] = ("10k", "Resistor_SMD", "R_0402_1005Metric", "C25744", "Basic", 0.001, "K1 NC feedback pull-up", pins_r0402)
    comps["R26"] = ("10k", "Resistor_SMD", "R_0402_1005Metric", "C25744", "Basic", 0.001, "K1 NO feedback pull-up", pins_r0402)
    comps["R30"] = ("10k", "Resistor_SMD", "R_0402_1005Metric", "C25744", "Basic", 0.001, "VBUS_PRESENT_N pull-up (USB absent)", pins_r0402)

    # Wire G6K contacts, coil, dual-cutoff U5, Q1, D4, and hardware interlock U6.6 = RELAY_GATE
    nets["CONS6"].append(("K1", "2"))
    nets["MOT6"].append(("K1", "3"))
    nets["TX_DRV"].append(("K1", "4"))
    nets["K1_NO_FB"] = [("K1", "5"), ("R26", "2")]
    nets["K1_NC_FB"] = [("K1", "7"), ("R25", "2")]
    nets["GND"].append(("K1", "6"))
    nets["GND"].append(("U5", "2"))
    nets["GND"].append(("C16", "2"))
    nets["GND"].append(("C_U5", "2"))
    nets["GND"].append(("R10", "2"))
    nets["GND"].append(("R24", "2"))
    nc.append(("U5", "4"))

    nets["VIN"].extend([("U5", "1"), ("C_U5", "1")])
    nets["+3V3"].extend([("R25", "1"), ("R26", "1"), ("R30", "1")])
    nets["VBUS_PRESENT_N"] = [("R30", "2")]
    nets["+5V_RLY"] = [("U5", "5"), ("C16", "1"), ("K1", "1"), ("D4", "1")]
    nets["RELAY_SW"] = [("K1", "8"), ("Q1", "3"), ("D4", "2")]
    nets["Q1_B"] = [("Q1", "1"), ("R9", "2"), ("R10", "1")]
    # Rev E / TreddyI hardware interlock matching origin/main firmware transfer sequence:
    # RELAY_GATE = RELAY_CMD AND TREAD_OK ; TX_GATE = TX_ENABLE AND TREAD_OK
    nets["RELAY_GATE"] = [("U6", "7"), ("U5", "3"), ("R9", "1"), ("R24", "1"), ("TP8", "1")]
    if ("U6", "6") not in nets["TREAD_OK"]:
        nets["TREAD_OK"].append(("U6", "6"))

    # 2. U1 ESP32-S3FN8 (8 MB Flash, 0 MB PSRAM) with Espressif 4.0 x 4.0 mm exposed pad (closes H1!)
    _swap("U1", "ESP32-S3FN8", "Package_DFN_QFN", "QFN-56-1EP_7x7mm_P0.4mm_EP4x4mm", "C2913196", "Extended", "ESP32-S3FN8 8MB QFN-56 EP4x4")

    # 3. U4 TPS3700DDCR in SOT-23-6 (C33002), U4.5 moved from VIN -> +3V3 with local C_U4 (closes H1!)
    _swap("U4", "TPS3700DDCR", "Package_TO_SOT_SMD", "SOT-23-6", "C33002", "Extended", "Window supervisor")
    nets["VIN"] = [m for m in nets["VIN"] if m != ("U4", "5")]
    nets["+3V3"].append(("U4", "5"))
    comps["C_U4"] = ("100nF", "Capacitor_SMD", "C_0402_1005Metric", "C307331", "Basic", 0.002, "U4 VDD local bypass", pins_c0402)
    nets["+3V3"].append(("C_U4", "1"))
    nets["GND"].append(("C_U4", "2"))

    # 4. Input protection & compact buck (zero-compromise ratings)
    if use_compact_inductor:
        _swap("D1", "SS34FA", "Diode_SMD", "D_SOD-123F", "C719833", "Extended", "Reverse polarity Schottky 3A 40V 80A IFSM SOD-123FL")
        _swap("L1", "WPN201610H2R2MT", "Inductor_SMD", "L_0805_2012Metric", "C97005", "Extended", "2.2uH 2.15A Isat 1.45A Irms buck")
    else:
        _swap("D1", "SS34", "Diode_SMD", "D_SMA", "C8678", "Basic", "Reverse polarity Schottky 3A 40V")
        _swap("L1", "2.2uH FTC303020D", "Inductor_SMD", "L_Changjiang_FTC303020D", "C7423318", "Extended", "2.2uH 6A Isat buck")
    _swap("D3", "SMF10A", "Diode_SMD", "D_SOD-123F", "C726899", "Extended", "10V TVS clamp")
    _swap("F1", "1206L075/24V", "Fuse", "Fuse_1206_3216Metric", "C49318369", "Extended", "24V 750mA 1206 PTC")
    if rj45_lcsc is not None:
        _swap("J1", "ZJLQ-RJ45-SMD5635-8P8C-04", "RJ45_SMD", "RJ45-SMD_MJ56881-B011", rj45_lcsc, "Extended", "Console RJ45 SMD 8P8C")
        _swap("J2", "ZJLQ-RJ45-SMD5635-8P8C-04", "RJ45_SMD", "RJ45-SMD_MJ56881-B011", rj45_lcsc, "Extended", "Motor RJ45 SMD 8P8C")

    # 5. Crystal, RF (genuine Johanson 2450AT18A0100001E w/ floating J4.2 per datasheet!), bypass, LEDs, supervisor divider
    _swap("X1", "S201640M9PF10PPM", "Crystal", "Crystal_SMD_2016-4Pin_2.0x1.6mm", "C7420784", "Extended", "40MHz 9pF +/-10ppm 2016 XTAL")
    _swap("J4", "2450AT18A0100001E", "RF_Antenna", "Johanson_2450AT18x100", "C17430588", "Extended", "2.4GHz Johanson ceramic chip antenna")
    nets["GND"] = [m for m in nets["GND"] if m != ("J4", "2")]
    if ("J4", "2") not in nc:
        nc.append(("J4", "2"))
    _swap("L2", "2.7nH SDCL1005", "Inductor_SMD", "L_0402_1005Metric", "C27123", "Extended", "2.7nH 0402 RF match")
    _swap("C21", "100nF", "Capacitor_SMD", "C_0402_1005Metric", "C307331", "Basic", "U7 VCC local bypass")
    _swap("LED1", "KT-0603W", "LED_SMD", "LED_0603_1608Metric", "C2290", "Basic", "Status LED white 0603")
    _swap("LED2", "KT-0603R", "LED_SMD", "LED_0603_1608Metric", "C2286", "Basic", "Power LED red 0603")
    _swap("R11", "220R", "Resistor_SMD", "R_0402_1005Metric", "C25091", "Basic", "LED1 white current limit (gentler)")
    _swap("R17", "150k", "Resistor_SMD", "R_0402_1005Metric", "C25755", "Preferred", "UV_SENSE divider top")
    _swap("R19", "255k", "Resistor_SMD", "R_0402_1005Metric", "C270623", "Extended", "OV_SENSE divider top")

    # 6. Apply shared datasheet-verified QFN-S3 electrical fixes (G6K mode: keeps U5/Q1/D4/K1 + 1kHz/100ms pump)
    clusters = {k: list(v) for k, v in base.clusters.items()}
    clusters.setdefault("W-RLY", [])
    for ref in ("K1", "U5", "C16", "C_U5", "D4", "Q1", "R9", "R10", "R24", "R25", "R26", "U6", "U7", "R6"):
        if ref not in clusters["W-RLY"]:
            clusters["W-RLY"].append(ref)
    clusters.setdefault("EAST", [])
    if "C_U4" not in clusters["EAST"]:
        clusters["EAST"].append("C_U4")

    qc.apply_qfn_s3_electrical_fixes(comps, nets, nc, dnp, clusters, has_usbc=False, relay_mode="g6k")
    # Re-apply 12pF XTAL caps matching 9pF +/-10ppm crystal & SOT-323 Q1/D8 space-saving swaps
    _swap("C30", "12pF", "Capacitor_SMD", "C_0402_1005Metric", "C1547", "Basic", "40MHz XTAL load 12pF C0G")
    _swap("C31", "12pF", "Capacitor_SMD", "C_0402_1005Metric", "C1547", "Basic", "40MHz XTAL load 12pF C0G")
    if use_compact_inductor:
        _swap("Q1", "MMBT3904WT1G", "Package_TO_SOT_SMD", "SOT-323_SC-70", "C58011", "Extended", "NPN relay coil driver SOT-323")
        _swap("D8", "LBAT54SWT1G", "Package_TO_SOT_SMD", "SOT-323_SC-70", "C12741", "Extended", "Liveness charge-pump rectifier SOT-323")

    # Trim redundant TPs to critical bring-up rails (J_PROG already exposes +3V3, GND, EN, IO0, U0TXD, U0RXD)
    keep_tps = ["TP1", "TP2", "TP8"]
    tp_refs = [t for t in base.tp_refs if t in keep_tps]
    for tp in list(base.tp_refs):
        if tp not in keep_tps:
            _remove(tp)

    # Preserve exact 4L 1-side Economic ENIG 1.6mm spec metadata (ENIG for flat 0.4mm-pitch QFN-56 pads)
    from dataclasses import replace
    spec = replace(
        base.spec,
        name=VARIANT_ID,
        relay_mode="g6k",
        copper_layers=4,
        sides="F",
        pofv=False,
        finish="ENIG",
        thickness_mm=1.6,
        inner_cu_um=15.2,
    )
    design = variants.DesignData(
        spec=spec,
        components=comps,
        nets=nets,
        nc=nc,
        dnp=dnp,
        tp_refs=tp_refs,
        clusters=clusters,
    )
    qc.verify_qfn_s3_electrical_audit(design, has_usbc=False, strict_all_fw_keys=True, relay_mode="g6k")
    return design


def verify_bom_and_electrical(use_compact_inductor: bool = False) -> tuple[dict, dict]:
    sys.path.insert(0, str(PARETO_DIR))
    import qfn_s3_prod_common as qc
    import catalog_probe

    PROD_DIR.mkdir(parents=True, exist_ok=True)
    design = build_pogo_g6k_prod_design(use_compact_inductor=use_compact_inductor)
    elec = qc.verify_qfn_s3_electrical_audit(design, has_usbc=False, strict_all_fw_keys=True, relay_mode="g6k")
    ELECTRICAL_AUDIT_JSON.write_text(json.dumps(elec, indent=2) + "\n", encoding="utf-8")
    print(
        f"Electrical audit PASS: VDD_SPI isolated, {len(elec['firmware_gpio_matches'])} GPIOs matched pins.rs, "
        f"CIN={elec['buck_mlcc_bias']['vin']['nominal_uf']}uF, COUT={elec['buck_mlcc_bias']['cout']['nominal_uf']}uF "
        f"(worst {elec['buck_mlcc_bias']['cout']['worst_uf']}uF)"
    )

    groups: dict[str, list[tuple[str, tuple]]] = {}
    for ref, comp in sorted(design.components.items()):
        if ref in design.dnp or not comp[3] or comp[4] == "none":
            continue
        groups.setdefault(comp[3], []).append((ref, comp))

    parts_report = []
    errors = []
    n_ext = n_pref = n_basic = 0
    for lcsc, members in sorted(groups.items()):
        first = members[0][1]
        refs = [m[0] for m in members]
        try:
            hits = catalog_probe.query(lcsc, 5)
            match = next((h for h in hits if h.get("componentCode") == lcsc), None)
            if match is None:
                errors.append(f"{lcsc} ({refs}): NOT FOUND on JLCPCB")
                rec = {"lcsc": lcsc, "error": "NOT FOUND"}
            else:
                rec = catalog_probe.summarize(match)
        except Exception as exc:
            errors.append(f"{lcsc} ({refs}): {exc}")
            rec = {"lcsc": lcsc, "error": str(exc)}
        fc = rec.get("feeder_class") or first[4]
        if fc == "Extended":
            n_ext += 1
        elif fc == "Preferred":
            n_pref += 1
        elif fc == "Basic":
            n_basic += 1
        parts_report.append({
            "lcsc": lcsc,
            "refs": refs,
            "value": first[0],
            "footprint": first[2],
            "declared_class": first[4],
            **rec,
        })
        if rec.get("stock", 0) < 100:
            errors.append(f"LOW STOCK {lcsc} ({refs}): stock={rec.get('stock')}")

    audit = {
        "checked_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "total_components": len(design.components),
        "dnp_refs": sorted(design.dnp),
        "assembled_parts": sum(len(m) for m in groups.values()),
        "unique_bom_lines": len(groups),
        "extended_lines": n_ext,
        "preferred_lines": n_pref,
        "basic_lines": n_basic,
        "errors": errors,
        "parts": parts_report,
    }
    BOM_AUDIT_JSON.write_text(json.dumps(audit, indent=2) + "\n", encoding="utf-8")
    print(
        f"BOM audit summary: assembled={audit['assembled_parts']}, unique={audit['unique_bom_lines']}, "
        f"ext={n_ext}, pref={n_pref}, basic={n_basic}, dnp={audit['dnp_refs']}, errors={len(errors)}"
    )
    if errors:
        for e in errors:
            print("  ERROR:", e)
    return elec, audit


def _run_sa_only_worker(args: tuple) -> tuple[bool, int, object, object, str]:
    board_l, board_w, seed, steps, halo_scale, use_compact = args
    sys.path.insert(0, str(PARETO_DIR))
    _patch_variants_build(use_compact)
    import sa_placer

    pinned, _rf_ko, sa_ko, _rf_nt, _rf_mko, tp_ko = layout_for_dims(board_l, board_w)
    pr, metrics = sa_placer.run_sa_single(
        VARIANT_ID, board_l, board_w, seed=seed, steps=steps, halo_scale=halo_scale,
        pinned_parts=pinned, extra_keepouts=sa_ko, tp_keepouts=tp_ko,
        pair_attractions=PAIR_ATTRACTIONS,
    )
    return pr.ok, seed, pr, metrics, pr.fail_reason


def _run_oracle_worker(args: tuple) -> dict:
    board_l, board_w, seed, pl, passes, timeout, threads, max_attempts, use_compact, out_dir_s = args
    sys.path.insert(0, str(PARETO_DIR))
    _patch_variants_build(use_compact)
    import oracle

    _pinned, rf_ko, _sa_ko, rf_notrack, rf_match_ko, _tp_ko = layout_for_dims(board_l, board_w)
    out_dir = Path(out_dir_s)
    res = oracle.evaluate(
        VARIANT_ID, board_l, board_w, out_dir=out_dir,
        passes=passes, timeout=timeout, threads=threads, place_res=pl, max_attempts=max_attempts,
        rf_keepout_rects=rf_ko, rf_fcu_notrack_rects=rf_notrack, rf_match_fcu_ko=rf_match_ko,
        ep_via_array=True, multi_pass_vias=True, define_jlc_stackup=True,
        critical_preroutes=False, fcu_rf_xtal_preroutes=True, safety_netclass=True,
        rf_antenna_side="F", bcu_rf_xtal_preroutes=False,
    )
    return {
        "ok": res.status == "PASS",
        "seed": seed,
        "status": res.status,
        "drc": res.drc_violations,
        "unconn": res.drc_unconnected,
        "unr": res.unrouted_nets,
        "reason": res.fail_reason,
        "out_dir": str(out_dir),
        "result": asdict(res),
        "placement": asdict(pl),
    }


def build_at_length(
    board_l: float,
    board_w: float = BOARD_W,
    *,
    use_compact: bool = True,
    n_sa: int = 16,
    sa_steps: int = 22000,
    halo_scale: float = 0.85,
) -> dict | None:
    """2-stage SA screen + Stage-2 Freerouting polish at ``board_l x board_w``."""
    sys.path.insert(0, str(PARETO_DIR))
    import sa_placer

    print(f"\n=== Trying Option A pogo_g6k_prod (4L 1-Side Econ) at {board_l:.1f} x {board_w:.1f} mm ({board_l*board_w:.0f} mm2, {n_sa} SA -> top 4 screen -> top 2 polish) ===", flush=True)
    ctx = mp.get_context("spawn")
    sa_tasks = [(board_l, board_w, seed, sa_steps, halo_scale, use_compact) for seed in range(n_sa)]
    legal: list[tuple[object, object]] = []
    with ProcessPoolExecutor(max_workers=min(6, n_sa), mp_context=ctx) as ex:
        for ok, seed, pr, metrics, reason in ex.map(_run_sa_only_worker, sa_tasks):
            if ok:
                legal.append((pr, metrics))
            else:
                print(f"  [SA] seed={seed} FAIL_PLACE: {reason[:90]}", flush=True)
    print(f"  [SA] {len(legal)}/{n_sa} legal placements", flush=True)
    if not legal:
        return None

    diverse = sa_placer._select_diverse(legal, top_k=min(4, len(legal)))
    winner = None
    with tempfile.TemporaryDirectory(prefix=f"pogo_g6k_{board_l:.0f}_") as td:
        tdp = Path(td)
        screen_tasks = [
            (board_l, board_w, i, pl, 16, 180, 2, 2, use_compact, str(tdp / f"scr_{i}"))
            for i, (pl, _m) in enumerate(diverse)
        ]
        screen_outs: list[tuple[int, dict]] = []
        with ProcessPoolExecutor(max_workers=min(4, len(screen_tasks)), mp_context=ctx) as ex:
            futs = {ex.submit(_run_oracle_worker, t): t[2] for t in screen_tasks}
            for fut in as_completed(futs):
                ci = futs[fut]
                try:
                    out = fut.result()
                except Exception as exc:
                    print(f"  [Screen] cand={ci} error: {exc}", flush=True)
                    continue
                print(
                    f"  [Screen] cand={ci} status={out['status']} drc={out['drc']} "
                    f"unconn={out['unconn']} reason={out['reason'][:80]}",
                    flush=True,
                )
                screen_outs.append((ci, out))
                if out["ok"] and winner is None:
                    winner = out
        if winner is None and screen_outs:
            screen_outs.sort(key=lambda pair: (
                0 if pair[1]["status"] == "PASS" else (1 if pair[1]["status"] == "FAIL_DRC" else 2),
                pair[1]["unconn"] if pair[1]["unconn"] is not None else 999,
                pair[1]["drc"] if pair[1]["drc"] is not None else 999,
            ))
            for ci, _sr in screen_outs[: min(2, len(screen_outs))]:
                if any(str(u).startswith("autorouter_no_output") for u in (_sr.get("unr") or [])):
                    continue
                if (_sr["unconn"] if _sr["unconn"] is not None else 999) > 5 and _sr["status"] != "FAIL_DRC":
                    continue
                pl, _m = diverse[ci]
                pol_dir = tdp / f"pol_{ci}"
                out = _run_oracle_worker((board_l, board_w, ci, pl, 25, 260, 2, 3, use_compact, str(pol_dir)))
                print(
                    f"  [Polish] cand={ci} status={out['status']} drc={out['drc']} "
                    f"unconn={out['unconn']} reason={out['reason'][:80]}",
                    flush=True,
                )
                if out["ok"]:
                    winner = out
                    break
        if winner is None:
            return None

        src = Path(winner["out_dir"])
        PROD_DIR.mkdir(parents=True, exist_ok=True)
        for fname in ("board.kicad_pcb", "board.kicad_pro", "board.kicad_dru", "result.json"):
            if (src / fname).is_file():
                shutil.copy2(src / fname, PROD_DIR / fname)
        (PROD_DIR / "placement.json").write_text(json.dumps(winner["placement"], indent=2) + "\n", encoding="utf-8")

    # Fresh KiCad CLI DRC verification with zone refill
    FAB_DIR.mkdir(parents=True, exist_ok=True)
    drc_json = FAB_DIR / "drc.json"
    subprocess.run(
        ["kicad-cli", "pcb", "drc", "--refill-zones", "--severity-all", "--format", "json", "--output", str(drc_json), str(PROD_DIR / "board.kicad_pcb")],
        check=True, capture_output=True, text=True, timeout=180,
    )
    drc_rep = json.loads(drc_json.read_text(encoding="utf-8"))
    n_viol = len(drc_rep.get("violations", []))
    n_unconn = len(drc_rep.get("unconnected_items", []))
    if n_viol != 0 or n_unconn != 0:
        raise RuntimeError(f"Fresh DRC failed at {board_l}x{board_w}: violations={n_viol}, unconnected={n_unconn}")
    print(f"Fresh kicad-cli DRC (--refill-zones --severity-all): 0 violations, 0 unconnected at {board_l:.1f} x {board_w:.1f} mm")

    # Write electrical audit JSON
    sys.path.insert(0, str(PARETO_DIR))
    import qfn_s3_prod_common as qc
    design = build_pogo_g6k_prod_design(use_compact_inductor=use_compact)
    elec = qc.verify_qfn_s3_electrical_audit(design, has_usbc=False, strict_all_fw_keys=True, relay_mode="g6k")
    ELECTRICAL_AUDIT_JSON.write_text(json.dumps(elec, indent=2) + "\n", encoding="utf-8")

    export_prod_fab(use_compact_inductor=use_compact)
    return winner


def export_prod_fab(use_compact_inductor: bool = True, rj45_lcsc: str | None = None) -> dict:
    import pcbnew
    from pcbnew import ToMM

    sys.path.insert(0, str(PARETO_DIR))
    import live_quote as lq
    sys.path.insert(0, str(REPO_ROOT / "hardware" / "TreddyI" / "tools"))
    import design as tre_i_design

    design = build_pogo_g6k_prod_design(use_compact_inductor=use_compact_inductor, rj45_lcsc=rj45_lcsc)
    spec = design.spec
    board_path = PROD_DIR / "board.kicad_pcb"
    FAB_DIR.mkdir(parents=True, exist_ok=True)
    stage = FAB_DIR / "_gerbers_stage"
    if stage.exists():
        shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir(parents=True, exist_ok=True)

    layers = ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu", "F.Mask", "B.Mask", "F.Paste", "B.Paste", "F.Silkscreen", "B.Silkscreen", "Edge.Cuts"]
    subprocess.run(
        [
            "kicad-cli", "pcb", "export", "gerbers", "--output", str(stage),
            "--layers", ",".join(layers), "--precision", "6", "--no-x2",
            "--subtract-soldermask", "--check-zones", str(board_path),
        ],
        check=True, capture_output=True, text=True, timeout=180,
    )
    subprocess.run(
        [
            "kicad-cli", "pcb", "export", "drill", "--output", str(stage),
            "--format", "excellon", "--drill-origin", "absolute",
            "--excellon-zeros-format", "decimal", "--excellon-oval-format", "route",
            "--excellon-units", "mm", str(board_path),
        ],
        check=True, capture_output=True, text=True, timeout=180,
    )
    for gjob in stage.glob("*.gbrjob"):
        gjob.unlink()
    lq._normalize_gerbers(stage)

    gerbers_zip = FAB_DIR / "pogo_g6k_prod-gerbers.zip"
    with zipfile.ZipFile(gerbers_zip, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for member in sorted(stage.iterdir()):
            if not member.is_file():
                continue
            info = zipfile.ZipInfo(member.name, date_time=ZIP_TIMESTAMP)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            zf.writestr(info, member.read_bytes(), zipfile.ZIP_DEFLATED, 9)
    shutil.rmtree(stage, ignore_errors=True)

    groups: dict[str, list[tuple[str, tuple]]] = {}
    bom_refs: set[str] = set()
    for ref, comp in sorted(design.components.items()):
        if ref in design.dnp or not comp[3] or comp[4] == "none":
            continue
        groups.setdefault(comp[3], []).append((ref, comp))
        bom_refs.add(ref)

    bom_buf = io.StringIO(newline="")
    bw = csv.writer(bom_buf, lineterminator="\n")
    bw.writerow(BOM_HEADER)
    for lcsc, members in groups.items():
        first = members[0][1]
        comment = max((m[1][0] for m in members), key=lambda v: (len(v), v))
        refs = [m[0] for m in members]
        bw.writerow([comment, ",".join(refs), first[2], lcsc, first[4], len(refs)])
    bom_csv = FAB_DIR / "BOM.csv"
    bom_csv.write_text(bom_buf.getvalue(), encoding="utf-8")

    rot_offsets = {**dict(tre_i_design.JLC_ROTATION_OFFSET_DEG), **PROD_ROTATION_OFFSET_DEG}
    pos_offsets = {**dict(tre_i_design.JLC_POSITION_OFFSET_MM), **PROD_POSITION_OFFSET_MM}
    board = pcbnew.LoadBoard(str(board_path))
    cpl_rows = []
    cpl_refs: set[str] = set()
    for fp in board.GetFootprints():
        ref = fp.GetReference()
        comp = design.components.get(ref)
        if comp is None or ref in design.dnp or not comp[3] or comp[4] == "none":
            continue
        lcsc = comp[3]
        x = ToMM(fp.GetPosition().x)
        y = ToMM(fp.GetPosition().y)
        rot = fp.GetOrientationDegrees()
        side = "B" if fp.GetLayer() == pcbnew.B_Cu else "F"
        dx, dy = pos_offsets.get(lcsc, (0.0, 0.0))
        if dx or dy:
            ang_r = math.radians(rot % 360 if side == "F" else (180 - rot) % 360)
            ox = dx * math.cos(ang_r) + dy * math.sin(ang_r)
            oy = -dx * math.sin(ang_r) + dy * math.cos(ang_r)
            x += ox if side == "F" else -ox
            y += oy
        angle = ((rot % 360 if side == "F" else (180 - rot) % 360) + rot_offsets.get(lcsc, 0)) % 360
        cpl_rows.append((ref, comp[0], comp[2], f"{x:.3f}mm", f"{-y:.3f}mm", f"{angle:.0f}", "Top" if side == "F" else "Bottom"))
        cpl_refs.add(ref)

    if bom_refs != cpl_refs:
        raise RuntimeError(f"BOM/CPL ref mismatch: bom-cpl={bom_refs - cpl_refs}, cpl-bom={cpl_refs - bom_refs}")

    cpl_rows.sort(key=lambda r: r[0])
    cpl_buf = io.StringIO(newline="")
    cw = csv.writer(cpl_buf, lineterminator="\n")
    cw.writerow(CPL_HEADER)
    cw.writerows(cpl_rows)
    cpl_csv = FAB_DIR / "CPL.csv"
    cpl_csv.write_text(cpl_buf.getvalue(), encoding="utf-8")

    print(f"Exported fab package: {gerbers_zip.name}, BOM.csv ({len(groups)} lines), CPL.csv ({len(cpl_rows)} parts)")
    return {
        "gerbers_zip": str(gerbers_zip),
        "bom_csv": str(bom_csv),
        "cpl_csv": str(cpl_csv),
        "bom_lines": len(groups),
        "cpl_parts": len(cpl_rows),
    }


def render_3d_views() -> dict[str, str]:
    board_path = PROD_DIR / "board.kicad_pcb"
    RENDERS_DIR.mkdir(parents=True, exist_ok=True)
    ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)

    views = [
        ("pogo_g6k_top.png", ["--side", "top", "--zoom", "1.02", "--light-top", "0.88", "--light-side", "0.45", "--light-camera", "0.35"]),
        ("pogo_g6k_bottom.png", ["--side", "bottom", "--zoom", "1.02", "--light-bottom", "0.88", "--light-side", "0.45", "--light-camera", "0.35"]),
        ("pogo_g6k_iso_front.png", ["--side", "top", "--perspective", "--floor", "--rotate", "-48,0,32", "--zoom", "0.86", "--light-top", "0.82", "--light-side", "0.52", "--light-camera", "0.38"]),
        ("pogo_g6k_iso_back.png", ["--side", "top", "--perspective", "--floor", "--rotate", "-48,0,-148", "--zoom", "0.86", "--light-top", "0.82", "--light-side", "0.52", "--light-camera", "0.38"]),
        ("pogo_g6k_side.png", ["--side", "front", "--perspective", "--floor", "--rotate", "22,0,18", "--zoom", "0.84", "--light-top", "0.85", "--light-side", "0.58", "--light-camera", "0.42"]),
    ]

    rendered: dict[str, str] = {}
    for fname, extra_args in views:
        out_r = RENDERS_DIR / fname
        subprocess.run(
            [
                "kicad-cli", "pcb", "render", "--quality", "high",
                "--use-board-stackup-colors", "--background", "opaque",
                "--width", "1600", "--height", "1100",
                *extra_args, "--output", str(out_r), str(board_path),
            ],
            check=True, capture_output=True, text=True, timeout=180,
        )
        art_dst = ARTIFACT_DIR / fname
        shutil.copy2(out_r, art_dst)
        rendered[fname] = str(art_dst)
        print(f"Rendered {fname} -> {art_dst}")
    return rendered


def render_scale_comparison() -> Path:
    import numpy as np
    from PIL import Image, ImageDraw, ImageFont

    res = json.loads((PROD_DIR / "result.json").read_text(encoding="utf-8"))
    bl, bw = float(res["board_l"]), float(res["board_w"])
    board_path = PROD_DIR / "board.kicad_pcb"

    with tempfile.TemporaryDirectory(prefix="pogo_g6k_alpha_") as td:
        alpha_png = Path(td) / "top_alpha.png"
        subprocess.run(
            [
                "kicad-cli", "pcb", "render", "--quality", "high",
                "--use-board-stackup-colors", "--background", "transparent",
                "--side", "top", "--zoom", "1.0",
                "--width", "1800", "--height", "1000",
                "--output", str(alpha_png), str(board_path),
            ],
            check=True, capture_output=True, text=True, timeout=180,
        )
        im = Image.open(alpha_png).convert("RGBA")
        arr = np.array(im)
        ys, xs = np.where(arr[:, :, 3] > 10)
        crop = im.crop((int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1))

    px_per_mm = 13.0
    margin_l, margin_t = 40, 82
    w_px, h_px = 1960, 1280
    canvas = Image.new("RGB", (w_px, h_px), (15, 23, 42))
    draw = ImageDraw.Draw(canvas)
    f_title = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 28)
    f_bold = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 21)
    f_reg = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 18)

    def px(xmm: float, ymm: float) -> tuple[int, int]:
        return (int(round(margin_l + xmm * px_per_mm)), int(round(margin_t + ymm * px_per_mm)))

    draw.text(
        (w_px // 2, 34),
        "True 1:1 Physical Scale Comparison — Option A: 4L Economic S3FN8 + G6K + Tag-Connect",
        fill=(248, 250, 252), font=f_title, anchor="mm",
    )

    # Row 1: TreddyI 75 x 22 mm
    ti_x0, ti_y0, ti_l, ti_w = 2.0, 2.0, 75.0, 22.0
    for jx0 in (ti_x0 - 1.4, ti_x0 + ti_l - 13.3 + 1.4):
        draw.rectangle([px(jx0, ti_y0 + 3.3), px(jx0 + 13.3, ti_y0 + 3.3 + 15.4)], fill=(51, 65, 85), outline=(148, 163, 184), width=2)
    draw.rectangle([px(ti_x0, ti_y0), px(ti_x0 + ti_l, ti_y0 + ti_w)], fill=(20, 83, 45), outline=(74, 222, 128), width=3)
    draw.multiline_text(
        px(ti_x0 + ti_l / 2.0, ti_y0 + ti_w / 2.0),
        "TreddyI (Rev I): 75.0 × 22.0 mm (1,650 mm²)\nMINI-1U + G6K + Horizontal USB-C",
        fill=(248, 250, 252), font=f_bold, anchor="mm", align="center", spacing=8,
    )

    # Row 2: Prior usbc_horiz 60 x 26 mm
    uh_x0, uh_y0, uh_l, uh_w = 2.0, 28.0, 60.0, 26.0
    draw.rectangle([px(uh_x0, uh_y0), px(uh_x0 + uh_l, uh_y0 + uh_w)], fill=(30, 58, 138), outline=(96, 165, 250), width=3)
    draw.multiline_text(
        px(uh_x0 + uh_l / 2.0, uh_y0 + uh_w / 2.0),
        "Prior PhotoMOS + USB-C: 60.0 × 26.0 mm (1,560 mm²)\nS3FH4R2 (4MB) + 4× PhotoMOS + BBM + Side USB-C",
        fill=(248, 250, 252), font=f_bold, anchor="mm", align="center", spacing=8,
    )

    # Row 3: New Option A pogo_g6k_prod
    pg_x0, pg_y0 = 2.0, 59.0
    full_l = bl + 2.8
    crop_resized = crop.resize((int(round(full_l * px_per_mm)), int(round(bw * px_per_mm))), Image.Resampling.LANCZOS)
    canvas.paste(crop_resized, px(pg_x0 - 1.4, pg_y0), mask=crop_resized)
    draw.rectangle([px(pg_x0, pg_y0), px(pg_x0 + bl, pg_y0 + bw)], outline=(52, 211, 153), width=3)
    dl_ti = 75.0 - bl
    dw_ti = 22.0 - bw
    ti_cmp = f"{dl_ti:.1f} mm shorter & {dw_ti:.1f} mm narrower" if dl_ti >= 0 else f"{abs(dl_ti):.1f} mm longer & {dw_ti:.1f} mm narrower"
    dl_uh = 60.0 - bl
    dw_uh = 26.0 - bw
    uh_cmp = f"{dl_uh:.1f}x{dw_uh:.1f} mm smaller" if dl_uh >= 0 else f"{dw_uh:.1f} mm narrower ({abs(dl_uh):.1f} mm longer)"
    draw.multiline_text(
        px(pg_x0 + full_l + 3.0, pg_y0 + bw * 0.48),
        f"pogo_g6k_prod (Option A, 4L Economic Top-Only)\n"
        f"PCB: {bl:.1f} × {bw:.1f} mm ({bl * bw:.0f} mm², centered RJ45s)\n"
        f"{ti_cmp} vs TreddyI (-{100.0 * (1.0 - bl * bw / 1650.0):.1f}% area)\n"
        f"{uh_cmp} vs PhotoMOS+USB-C (-{100.0 * (1.0 - bl * bw / 1560.0):.1f}% area)\n"
        f"ESP32-S3FN8 (8MB, EP4×4) + G6K + B.Cu Tag-Connect",
        fill=(209, 250, 229), font=f_bold, anchor="lm", spacing=6,
    )

    q_cx, q_cy, q_r = 98.0, 14.0, 24.26 / 2.0
    draw.ellipse([px(q_cx - q_r, q_cy - q_r), px(q_cx + q_r, q_cy + q_r)], fill=(71, 85, 105), outline=(203, 213, 225), width=3)
    draw.multiline_text(px(q_cx, q_cy), "US Quarter\n24.26 mm dia\n(1:1 scale)", fill=(248, 250, 252), font=f_reg, anchor="mm", align="center", spacing=6)

    sb0, sb1 = px(2.0, 88.0), px(12.0, 88.0)
    draw.line([sb0, sb1], fill=(250, 204, 21), width=5)
    draw.text((sb1[0] + 12, sb1[1]), "10.0 mm (1:1 scale)", fill=(250, 204, 21), font=f_reg, anchor="lm")

    RENDERS_DIR.mkdir(parents=True, exist_ok=True)
    ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
    out_local = RENDERS_DIR / "pogo_g6k_scale_compare.png"
    out_art = ARTIFACT_DIR / "pogo_g6k_scale_compare.png"
    canvas.save(out_local)
    shutil.copy2(out_local, out_art)
    print(f"Rendered pogo_g6k_scale_compare.png -> {out_art}")
    return out_art


async def _run_live_quote_async(chrome_router_profile: str | None = None) -> dict:
    sys.path.insert(0, str(PARETO_DIR))
    sys.path.insert(0, str(REPO_ROOT / "hardware" / "Esp32Tap" / "tools"))
    import econ_probe as ep
    import jlc_quote as jq

    res_meta = json.loads((PROD_DIR / "result.json").read_text(encoding="utf-8"))
    gerbers_zip = FAB_DIR / "pogo_g6k_prod-gerbers.zip"
    bom_csv = FAB_DIR / "BOM.csv"
    cpl_csv = FAB_DIR / "CPL.csv"
    if not (gerbers_zip.is_file() and bom_csv.is_file() and cpl_csv.is_file()):
        raise FileNotFoundError(f"Missing fab files in {FAB_DIR}; run --build first")

    jq.UPLOAD_ALLOWED_DIRS = (FAB_DIR.resolve(),)
    result: dict = {
        "probed_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "id": "pogo_g6k_prod",
        "board_l": res_meta["board_l"],
        "board_w": res_meta["board_w"],
        "layers": res_meta["layers"],
        "pcba_type_requested": "Economic",
        "side": "Top Side",
        "qty": 5,
        "warnings": [],
    }
    gerbers = jq.load_upload(gerbers_zip, "gerbers")
    bom_up = jq.load_upload(bom_csv, "bom")
    cpl_up = jq.load_upload(cpl_csv, "cpl")

    async def _run_on_context(context, *, close_page_on_exit: bool) -> dict:
        await ep.guard_network(context, PROD_DIR / "quote_requests.log", result)
        page = await context.new_page() if close_page_on_exit else (context.pages[0] if context.pages else await context.new_page())
        if close_page_on_exit:
            await page.set_viewport_size({"width": 1400, "height": 1000})
        page.set_default_timeout(90000)
        try:
            await page.goto(jq.JLC_QUOTE_URL, wait_until="domcontentloaded")
            try:
                await page.wait_for_function(
                    "() => { const t = (document.body && document.body.innerText) || ''; const l = t.toLowerCase(); return location.href.includes('passport.jlcpcb.com') || l.includes('captcha') || l.includes('verify you are human') || t.includes('My Account'); }",
                    timeout=12000,
                )
            except Exception:
                pass
            await ep.check_no_captcha_or_login(page)
            await page.wait_for_function(
                "() => Boolean(document.querySelector('input[type=file]') && document.body && document.body.innerText && (document.body.innerText.includes('Add gerber file') || document.body.innerText.includes('Re-Upload')))",
                timeout=45000,
            )
            await page.wait_for_timeout(1500)
            await ep.check_no_captcha_or_login(page)
            await ep.assert_cart_zero(page, "start", result)

            await page.locator("input[type=file]").first.set_input_files(gerbers.payload())
            await page.wait_for_function(
                "() => Boolean(document.body && document.body.innerText && document.body.innerText.includes('Detected 4 layer'))",
                timeout=120_000,
            )
            await page.wait_for_timeout(3500)

            await ep.option(page, "PCB Thickness", "1.6mm")
            await ep.option(page, "PCB Color", "Green")
            await ep.option(page, "Surface Finish", "ENIG")
            result["bare_board_charges"] = ep.charges_block(await jq.body_text(page))

            await jq.guarded_click(page, "div.switch-box")
            await page.wait_for_timeout(2500)
            await ep.handle_dialogs_stay_economic(page, result, "enable-pcba", allow_switch_to_standard=False)

            await jq.guarded_click(page, 'button:visible:text-is("Economic")')
            await page.wait_for_timeout(1800)
            await ep.handle_dialogs_stay_economic(page, result, "pcba-tier", allow_switch_to_standard=False)

            await jq.guarded_click(page, 'button:visible:text-is("Top Side")')
            await page.wait_for_timeout(1800)
            await ep.handle_dialogs_stay_economic(page, result, "pcba-side", allow_switch_to_standard=False)

            result["pcba_type_selected"] = await ep.selected(page, "PCBA Type")
            result["assembly_side_selected"] = await ep.selected(page, "Assembly Side")
            result["assembly_page_charges"] = ep.charges_block(await jq.body_text(page))
            print(f"[quote] Selected: PCBA={result['pcba_type_selected']} Side={result['assembly_side_selected']}", flush=True)

            await page.wait_for_timeout(3000)
            await ep.go_to_bom_upload_and_process(page, result, bom_up, cpl_up)
            lcsc_map = jq.bom_lcsc_by_reference(bom_up.data)
            for _ in range(55):
                cand = None
                for r in await page.locator("tr:has(label.el-checkbox:not(.is-checked)):visible").element_handles():
                    cells = await r.evaluate("r => [...r.querySelectorAll('td')].map(c => c.innerText.trim().replace(/\\s+/g, ' '))")
                    info = ep.bom_row_info(cells)
                    if info:
                        for c_txt in cells[:2]:
                            c_refs = [x.strip() for x in c_txt.split(",") if x.strip()]
                            if c_refs and all(x in lcsc_map for x in c_refs):
                                info["refs"] = c_refs
                                break
                        cand = (r, info)
                        break
                if cand is None:
                    break
                r, info = cand
                wanted = {lcsc_map.get(ref) for ref in info["refs"]}
                if set(info["lcsc"]) != wanted or "No Part Selected" in info["detail"]:
                    raise jq.QuoteError(f"BOM mismatch on {info['refs']}: {info['lcsc']} vs {wanted} | {info['detail']}")
                cb = await r.query_selector("label.el-checkbox")
                await cb.click()
                await page.wait_for_timeout(1400)
                await ep.handle_dialogs_stay_economic(page, result, f"confirm-{info['refs'][0]}", allow_switch_to_standard=False)

            flat = " ".join((await jq.body_text(page)).split())
            m = re.search(r"Total\s+(\d+)\s+parts detected\s+(\d+)\s+Parts confirmed", flat)
            if m:
                result["parts_detected"], result["parts_confirmed"] = int(m.group(1)), int(m.group(2))
            print(f"[quote] BOM confirmed: {result.get('parts_confirmed')}/{result.get('parts_detected')}", flush=True)

            ep.require_no_blocked(result)
            await ep.next_step(page, result, "smt")
            await page.wait_for_timeout(6000)
            await ep.check_no_captcha_or_login(page)
            await ep.handle_dialogs_stay_economic(page, result, "bom-next", allow_switch_to_standard=False)

            # Dismiss any X-only info modal (e.g., footprint/3D model notice for new LCSC part)
            for dlg_sel in (".el-dialog:visible", ".el-message-box:visible"):
                dlgs = page.locator(dlg_sel)
                for di in range(await dlgs.count()):
                    d = dlgs.nth(di)
                    d_txt = " ".join((await d.inner_text()).split())
                    if d_txt:
                        result.setdefault("info_notices", []).append(d_txt)
                    for close_sel in (".el-dialog__headerbtn:visible", ".el-message-box__headerbtn:visible", 'button[aria-label="Close"]:visible', "i.el-dialog__close:visible"):
                        cb_loc = d.locator(close_sel)
                        if await cb_loc.count() > 0:
                            await cb_loc.first.click()
                            await page.wait_for_timeout(1200)
                            break

            if "offset from the PCB" in await jq.body_text(page):
                result["warnings"].append("JLC reports placements offset from the PCB")
                if await page.locator('text="Cancel" >> visible=true').count() > 0:
                    await jq.guarded_click(page, 'text="Cancel" >> visible=true')
                    await page.wait_for_timeout(1500)
            await ep.handle_dialogs_stay_economic(page, result, "preview", allow_switch_to_standard=False)

            # Capture placement preview screenshot when WebGL canvas is visible
            canvas_visible = False
            try:
                await page.wait_for_selector("canvas", state="visible", timeout=20_000)
                canvas_visible = True
            except Exception:
                result["placement_preview_note"] = "Canvas hidden (WebGL unavailable in browser)"

            if canvas_visible:
                preview_local = PROD_DIR / "jlc_placement_preview.png"
                preview_art = ARTIFACT_DIR / "pogo_g6k_jlc_preview.png"
                ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
                try:
                    await page.wait_for_function(
                        "() => !document.body.innerText.includes('Rendering 3D models')",
                        timeout=30_000,
                    )
                except Exception:
                    pass
                canvas_loc = page.locator("canvas").first
                await page.evaluate(
                    "() => { const c = document.querySelector('canvas'); if (c) c.scrollIntoView({block: 'center', inline: 'center'}); }"
                )
                await page.wait_for_timeout(1800)
                await canvas_loc.screenshot(path=str(preview_local))
                shutil.copy2(preview_local, preview_art)
                result["placement_preview_png"] = str(preview_art)
                print(f"[quote] Saved placement preview -> {preview_art}", flush=True)

            ep.require_no_blocked(result)
            await ep.next_step(page, result, "smt")
            await page.wait_for_timeout(2500)
            await ep.handle_dialogs_stay_economic(page, result, "preview-next", allow_switch_to_standard=False)
            await page.wait_for_function("document.body.innerText.includes('Total Price')", timeout=180_000)
            await jq.disable_ordering(page)
            await page.wait_for_timeout(3500)
            await jq.disable_ordering(page)
            await ep.check_no_captcha_or_login(page)

            text = await jq.body_text(page)
            result["charges"] = jq.parse_charges(text)
            result["price_drawer"] = ep.charges_block(text)
            jq.charge_warnings(result)
            await ep.assert_cart_zero(page, "end", result)
            ep.require_no_blocked(result)
            result["live_total_usd"] = float(result["charges"].get("Total Price", 0.0))
            result["safety"] = {
                "cart_always_zero": (result.get("cart_badge_start") == "0" and result.get("cart_badge_end") == "0"),
                "blocked_requests_total": len(result.get("blocked_requests", [])),
            }
            LIVE_QUOTE_JSON.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            print(f"[quote] Live JLCPCB Total=${result['live_total_usd']:.2f} | Safety={result['safety']}", flush=True)
            return result
        finally:
            try:
                await ep.assert_cart_zero(page, "finally", result)
            finally:
                if close_page_on_exit:
                    try:
                        await context.unroute("**/*")
                    except Exception:
                        pass
                    try:
                        await page.close()
                    except Exception:
                        pass

    if chrome_router_profile:
        from playwright.async_api import async_playwright

        key_path = Path.home() / ".config" / "chrome-router" / "keys" / f"{chrome_router_profile}.key"
        token = key_path.read_text(encoding="utf-8").strip()
        cdp_url = f"https://chrome.i.oursilverfamily.com/cdp/{chrome_router_profile}"
        async with async_playwright() as pw:
            browser = await pw.chromium.connect_over_cdp(
                cdp_url,
                headers={"Authorization": f"Bearer {token}"},
            )
            try:
                context = browser.contexts[0] if browser.contexts else await browser.new_context(viewport={"width": 1400, "height": 1000})
                return await _run_on_context(context, close_page_on_exit=True)
            finally:
                await browser.close()

    async with await jq.open_browser(headed=False) as context:
        return await _run_on_context(context, close_page_on_exit=False)


def main() -> int:
    ap = argparse.ArgumentParser(description="Option A: ESP32-S3FN8 (EP4x4) + G6K + B.Cu Tag-Connect prod builder")
    ap.add_argument("--verify-bom", action="store_true")
    ap.add_argument("--sweep", action="store_true")
    ap.add_argument("--build", action="store_true")
    ap.add_argument("--length", type=float, default=70.0)
    ap.add_argument("--width", type=float, default=BOARD_W)
    ap.add_argument("--render", action="store_true")
    ap.add_argument("--scale-only", action="store_true")
    ap.add_argument("--quote", action="store_true")
    ap.add_argument("--chrome-router", default=None, help="Attach to persistent chrome-router CDP profile (e.g., jlcpcb)")
    ap.add_argument("--full-inductor", action="store_true", help="Use FTC303020D/SS34 SMA instead of compact WPN201610H2R2MT/SS34FA")
    ap.add_argument("--rj45-lcsc", default=None, help="Override J1/J2 LCSC part code (e.g., C55547808)")
    ap.add_argument("--export-fab", action="store_true", help="Re-export Gerbers, BOM.csv, CPL.csv only")
    args = ap.parse_args()
    use_compact = not args.full_inductor

    if args.verify_bom:
        verify_bom_and_electrical(use_compact_inductor=use_compact)
    if args.sweep:
        winner = None
        for L, W in SWEEP_CANDIDATES:
            winner = build_at_length(L, W, use_compact=use_compact, n_sa=16, sa_steps=20000)
            if winner is not None:
                print(f"\n*** WINNER: {L:.1f} x {W:.1f} mm ({L * W:.0f} mm^2) ***")
                break
        if winner is None:
            print("No sweep candidate passed!", file=sys.stderr)
            return 1
    elif args.build:
        winner = build_at_length(args.length, args.width, use_compact=use_compact, n_sa=16, sa_steps=20000)
        if winner is None:
            print(f"Build failed at {args.length:.1f} x {args.width:.1f} mm!", file=sys.stderr)
            return 1
    if args.export_fab:
        export_prod_fab(use_compact_inductor=use_compact, rj45_lcsc=args.rj45_lcsc)
    if args.render:
        render_3d_views()
    if args.scale_only:
        render_scale_comparison()
    if args.quote:
        asyncio.run(_run_live_quote_async(chrome_router_profile=args.chrome_router))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
