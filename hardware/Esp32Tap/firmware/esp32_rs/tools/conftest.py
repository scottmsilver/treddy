"""Collection rules for esp32_rs/tools/ when pytest is invoked from ABOVE
this directory (the mandated repo gate, `python3 -m pytest hardware/Esp32Tap`).

`qemu_harness/` is not collected here. It is run in full by
`tools/run_harness.sh` (S1-S7 + encoder tests), which sets rootdir to that
directory and therefore never loads this file. `qemu_scenarios/` (S8) stays
collected by the repo gate.
"""

from __future__ import annotations

collect_ignore = ["qemu_harness"]
