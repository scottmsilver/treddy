# Freerouting (autorouter) pin

- Version: 2.6.0 (released 2026-11-25)
- Artifact: `freerouting-cli-2.6.0-linux-x64.tar.gz` (native binary, no JVM needed)
- URL: https://github.com/freerouting/freerouting/releases/download/v2.6.0/freerouting-cli-2.6.0-linux-x64.tar.gz
  (constants `FR_VERSION`, `FR_URL_BASE`, `FR_SHA256` live in `autoroute.py`; override base with `FREEROUTING_URL_BASE`)
- sha256: `dafccebde17577c6752e755eaba40504a6b37df03842b57be8b1bc9d17132445`
  (matches upstream `freerouting-cli-2.6.0-checksums.txt`; autoroute.py verifies it before extracting)
- Extracted `freerouting-cli-2.6.0` sha256: `b2f9227b9fca5f63b0f48b678fc269b86fb8fd36ccc35e538e16ba069f6d3e65`
  (`FR_EXE_SHA256`; checked before every run, since the cache is writable)
- Cache: `~/.cache/freerouting/` (not in git; `FREEROUTING_CACHE` overrides)

Why the CLI binary and not the jar: every `freerouting-<ver>.jar` from 2.1.0 through 2.6.0 is
compiled for Java 21-25 (class file 65-69); this machine has only Java 17. The CLI build is
a self-contained native executable. (Jar 2.6.0 sha256 a2929fe3...5729, unused.)

## Usage
    hardware/CouplerTap/tools/route/autoroute.py board.kicad_pcb [-o out.kicad_pcb] [--passes N] [--timeout S] [--keep-partial]
                                                 [--route-layers F.Cu,B.Cu] [--threads N] [--set key=value ...]
Exports DSN (pcbnew), routes headless, imports SES, saves, then counts unrouted
connections with `kicad-cli pcb drc`; exit 1 on any failure, timeout, or unrouted connection.
Work files go in `<board>.route/`.

The routed board goes to a candidate in `<board>.route/`; `out` (default: the input) is replaced
only when no connection is left unrouted, or always with `--keep-partial` (gen_pcb.py's repair
rounds use it). pcbnew steps and the kicad-cli DRC have timeouts (`STEP_TIMEOUT`, `DRC_TIMEOUT`);
`KICAD_CLI` overrides the kicad-cli path.

- `--route-layers` limits the layers tracks may use. Freerouting treats a KiCad "power" layer
  with no plane as a signal layer, and a track keep-out on a layer also blocks vias through it,
  so the limit is written into the DSN as an `autoroute_settings` scope (`layer_rule ... (active off)`).
- `--set key=value` passes `--router.key=value` (for example `copper_to_edge_clearance_um=350`,
  `autorouter.via_touching_pad=false`).
- `--threads` sets the optimizer thread count. One thread makes each optimizer pass take minutes.

## How gen_pcb.py uses it
`tools/gen_pcb.py` routes only the signal nets, on F.Cu and B.Cu. The plane nets (GND, +3V3,
+8V_RAW) are fanned out by the generator first; in the router's copy of the board their pads have
no net and their stubs and vias are keep-outs. The run is not repeatable from one invocation to
the next, so a complete result is pinned in `kicad/CouplerTap.routes.json` with a hash of the
router input and reused until that input changes (`--reroute` forces a new run, about 5 minutes).
After the run, every via is moved at least `layout.VIA_PAD_GAP` from every SMD pad (the solder-mask
dam), stretching or jogging its tracks. Nets whose vias cannot be moved, or that the router left
unrouted, are routed again from scratch with their vias given to the router `layout.REPAIR_VIA_GROW`
wider than built (a twin net class), so the router keeps the dam itself (`Generator.repair`).

## Proof (throwaway 4-layer board, `make_testboard.py`: 16 passives + 2 SOT-23 + SOIC-8 on both sides)
- Before: DRC unconnected_items = 37, violations = 0
- After autoroute.py: exit 0, DRC unconnected_items = 0, violations = 0 (103 segments, 14 vias, ~4 s)

## Codex assessment (codex exec, read-only)
Reputation good (KiCad-documented, ~2.1k stars); actively maintained (2.5.0/2.6.0 in Oct/Nov 2026,
funding flagged as sustainability risk); GPLv3 (running as a separate tool leaves our PCB licence
untouched; redistributing the binary triggers GPL obligations); attack surface moderate (malformed
input parsing, resource exhaustion; CLI still initializes analytics and tries a GitHub version
check; a compromised binary runs with our user's rights).
Verdict: 7/10, adopt 2.6.0 pinned with verified SHA-256, ideally network-disabled, with a timeout.
We pin the sha256 and enforce a timeout; network isolation is not yet enforced (open item).

## Fallback
Rev E's grid router `hardware/Esp32Tap/tools/gen_pcb.py` if Freerouting fails on the real board.
