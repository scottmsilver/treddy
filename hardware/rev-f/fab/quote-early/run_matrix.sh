#!/usr/bin/env bash
# Unauthenticated price matrix: board-page and assembly-page charges only.
set -u
cd "$(dirname "$0")"
PY=/home/ssilver/development/camoufox-play/.venv/bin/python
run() { name=$1; shift; echo "=== $name: $*"; timeout 400 "$PY" quote_coupler.py --out "runs/$name" "$@" 2>&1 | tail -4; }
run single-hasl-q5-asm   --finish "LeadFree HASL" --pcb-qty 5  --pcba-qty 5  --stop-before-next
run single-hasl-q10-asm  --finish "LeadFree HASL" --pcb-qty 10 --pcba-qty 10 --stop-before-next
run single-enig-q5-asm   --finish ENIG            --pcb-qty 5  --pcba-qty 5  --stop-before-next
run single-enig-q10-asm  --finish ENIG            --pcb-qty 10 --pcba-qty 10 --stop-before-next
run p2x3-hasl-q5-asm     --panel 2x3 --finish "LeadFree HASL" --pcb-qty 5 --pcba-qty 2 --stop-before-next
run p2x3-enig-q5-asm     --panel 2x3 --finish ENIG            --pcb-qty 5 --pcba-qty 2 --stop-before-next
run p2x2-hasl-q5-asm     --panel 2x2 --finish "LeadFree HASL" --pcb-qty 5 --pcba-qty 2 --stop-before-next
run p2x2-hasl-q5-asm3    --panel 2x2 --finish "LeadFree HASL" --pcb-qty 5 --pcba-qty 3 --stop-before-next
run p2x2-enig-q5-asm     --panel 2x2 --finish ENIG            --pcb-qty 5 --pcba-qty 2 --stop-before-next
