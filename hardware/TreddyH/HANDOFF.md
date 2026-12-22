# Treddy Rev H: handoff (2026-11-30, 10:40)

> **Superseded.** The work below was finished at 52.0 mm; see [`README.md`](README.md). The next
> revision is [Rev I](../TreddyI/README.md).

The task is unchanged: read `hardware/TreddyH/BRIEF.md` (the original brief). Its
rules, gates and final-report format all still apply. This file says where the
work stands and what's next. Work only in `hardware/TreddyH/`.

## Where it stands (checked by Claude at 10:38)

- The generator is 6-layer: JLC06121H-3313, 1.2 mm, ENIG, free POFV. GND plane
  on In4.Cu, +3V3/+8V_RAW on In1.Cu, POFV via-in-pad ties, 0.40/0.20 vias,
  0.20 fan-out clearance, 16-gon keepouts. Jacks flush (JACK_X = 8.02).
- Placement-only checks fail below about 50.5 mm (courtyards and silk). See
  `length_log.md`.
- The last routing round (started about 10:34) was stopped by the user at about
  10:36. DRC (`kicad-cli pcb drc --format json --severity-all`) on what it left:

  | Length | `Treddy-routed.kicad_pcb` (raw route) | `Treddy.kicad_pcb` (generator output) |
  |---|---|---|
  | 50.5 | 4 viol, 0 unconnected | 4 viol, 112 unconnected (killed mid-write) |
  | 51.0 | 4 viol, 0 unconnected | 4 viol, 112 unconnected (killed mid-write) |
  | **52.0** | 4 viol, 0 unconnected | **0 viol, 0 unconnected** |
  | 53.0 | 4 viol, 0 unconnected | 0 viol, 1 unconnected |

  Each raw route has the same 4 violations (2 solder_mask_bridge, 2 clearance);
  the generator's post-route step cleared them at 52.0. **52.0 mm is DRC-clean
  but has not been through any other gate.** 50.5 and 51.0 routed with 0
  unconnected and only need the generator's finishing step to complete.
- `length_log.md` still shows 51/52/53 as RUNNING and has no 50.5 row. Update it.
- The enclosure (`enclosure/DIMENSIONS.md`, STLs, PNGs) was built and validated
  against the 51.0 mm board: 53.8 x 19.3 x 20.9 mm, 21.7 cm^3 (Rev G: 64.4 x
  19.6 x 21.6, 27.3 cm^3). Redo it for the final length.
- Thermal, panel tab fix, export_fab for 6 layers, the test-suite updates and
  the README rules table are not done, or not verified.
- `hardware/CouplerTapG/`, `Esp32Tap/` and `CouplerTap/` are untouched
  (checksums match). Keep it that way.

## Next steps

1. Finish 50.5 and 51.0 without re-routing. Rebuild each from its pinned route:
   `TREDDY_BOARD_L=<L> /usr/bin/python3 hardware/TreddyH/tools/gen_pcb.py --work
   hardware/TreddyH/kicad/.route-<L> --routes
   hardware/TreddyH/kicad/.route-<L>/Treddy.routes.json --output
   hardware/TreddyH/kicad/.route-<L>/Treddy.kicad_pcb` (check `--help` for the
   exact flags). Then DRC it. Freerouting is deterministic, so a reroute re-rolls
   everything: only reroute when a rebuild can't be fixed locally.
2. Pick the shortest length that is 0/0. Promote it to `kicad/Treddy.kicad_pcb`
   and `kicad/Treddy.routes.json` (the main files are still Rev G's 61 mm board),
   and set that length as the generator default so a plain rebuild reproduces
   it byte for byte.
3. In parallel, use subagents for: pass-through thermal on the 1.2 mm stackup
   (is 0.5 oz inner enough?), the enclosure at the final length, the panel tab
   count, `export_fab.py` (6 copper layers, POFV in the drill and fab notes,
   CPL rotations), the test updates for 6 layers, and the renders.
4. Run every gate in BRIEF.md on the final board, and write the README rules
   table (every relaxed rule or changed test, with its reason).
5. Final report in BRIEF.md's format.

## Rules that bit last time

- **Never `pkill -f`, `pgrep -f | xargs kill` or `killall` by name.** Your own
  command line contains these file names, and that is how the first run killed
  itself. Record `$!` for each job you start and kill only those PIDs.
- Keep scratch files inside `hardware/TreddyH/kicad/.scratch/`, not `/tmp`.
  Delete the earlier `/tmp` leftovers: `/tmp/probe50`, `/tmp/probe51*`,
  `/tmp/test51.*`, `/tmp/drc*.json`, `/tmp/dsn_check.py`.
- Before the final report, delete the `.route-*` and `.route-diag-*` work dirs
  except the winning one, and leave no processes running.
- No git. No JLC quote, cart, order or account tools. Never read `.jlc_key`.
- Stop after about 2.5 hours whether or not it validates. Don't claim a gate
  passed unless you ran it and saw it pass.
