"""Collection rules for firmware/tools/ when pytest is invoked from ABOVE
this directory (`make tools-test`).

`qemu_harness/` is not collected here. It is run in full by
`tools/run_harness.sh` (S1-S7 + encoder tests), which sets rootdir to that
directory and therefore never loads this file. `make tools-test` also
skips `qemu_scenarios/` (S8), which needs a built image; see the firmware README.
"""

from __future__ import annotations

collect_ignore = ["qemu_harness"]
