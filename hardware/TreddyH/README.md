# Treddy (CouplerTap Rev H)

**Status: HOLD, inherited from Esp32Tap Rev E, CouplerTap Rev F and Rev G.** Do not
submit fabrication, authorize substitutions, pay, or connect an Emulate-capable
build to a treadmill until Rev E's vendor, firmware, harness and bench gates are
closed and the open items below (including JLC quote and placement preview) are
resolved. Nothing here was quoted, ordered or added to a cart.

Treddy Rev H is the 6-layer POFV (epoxy-filled, copper-capped via-in-pad) shrink
of Rev G: **52.0 x 16.2 x 1.2 mm** (`-9.0 mm` shorter than Rev G's `61.0 x 16.2 mm`
board), with Black solder mask + ENIG, flush RJ45 jacks (`JACK_X = 8.02 mm`), flush
USB-C (`J3_OVERHANG = 1.40 mm`), inline status/power LEDs, and a **54.80 x 19.30 x 20.60 mm**
(`21.787 cm^3`, `-20.1%` vs Rev G's `27.265 cm^3`) chamfered two-part snap enclosure.
The directory is `hardware/TreddyH/`; the board, its files and its silkscreen are
named `Treddy` (`Rev H`).

## Where it stands

The board in `kicad/Treddy.kicad_pcb` (`52.0 x 16.2 x 1.2 mm`) is locally
validated and fab-exported:
- **DRC**: `0 violations, 0 unconnected` at every severity (`kicad-cli pcb drc --format json --severity-all`).
- **Fab package & 3D viewer** (`fab/`): 6-layer Gerbers (Black solder mask), Excellon drill with POFV vias (`0.200`, `0.250`, `0.400 mm`) and NPTH pegs (`0.650`, `1.200 mm`), `BOM.csv`, `CPL.csv`, 3D renders (`Treddy-top.png`, `Treddy-bottom.png`), `Treddy-3d.glb`, and self-contained offline interactive 3D viewer (`Treddy-3d-viewer.html`).
- **Assembly panel** (`kicad/Treddy-panel.kicad_pcb`, `fab/panel/`): 2 x 3 KiKit panel with 5 mouse-bite tabs per board (`y_max: [19.18, 40.03]`, `y_min: [21.375, 31.01, 40.645]`), 0 error DRC violations, 0 unconnected.
- **Pass-through thermal**: PASS at 1 oz inner copper (`+4.1 C` at `35 um` / `+5.2 C` at `30 um` conservative JLC finished minimum across the narrowest `3.517 mm` `+8V_RAW` cross-section; 0.5 oz inner copper fails at `+16.0 C`).
- **Enclosure** (`enclosure/`): validated (`76` checks/probes pass, `0` fail, `0` skip), closed-manifold STLs (`treddy_base.stl`, `treddy_lid.stl`) and 4 PNG renders regenerated with `0.8 mm` chamfers, `0.3 mm` V-groove shadow-line seam, beveled pill USB-C slot (`R1.45`), and inline `LED1`/`LED2` light pipes.
- **Length search**: `50.5 mm` (`0/1`), `51.0 mm` (`0/2`), **`52.0 mm` (`0/0`)**, `53.0 mm` (`0/1`). See `length_log.md`.

## Stackup and board thickness

Rev H uses JLCPCB's 6-layer controlled-impedance 1 oz inner-copper stackup **`JLC061211-7628`** (`1.202 mm` nominal)
at **1.2 mm** board thickness with **Black** solder mask, **ENIG** finish, and **free POFV** (epoxy-filled,
copper-capped via-in-pad, included free by JLCPCB on 6+ layer boards for 0.15–0.55 mm
vias with ENIG) and **1 oz inner copper** (`0.030 mm` finished inner thickness in JLC's
stackup table, vs `JLC06121H-3313` which is `0.5 oz` / `15.2 um` only; `JLC061211-3313` is
`1.087 mm` nominal and mismatches `1.2 mm`, whereas `JLC061211-7628` is `1.202 mm`):

| Layer | Type / Material | Thickness | Assignment |
|---|---|---|---|
| `F.Cu` | Copper (1 oz) | 0.035 mm | Signals, GND pour (`491.61 mm^2`), J1/J2, K1, gates, LEDs, U5, TP1, TP12 |
| `dielectric 1` | Prepreg `7628*1` | 0.203 mm | — |
| `In1.Cu` | Power plane (1 oz) | 0.030 mm | `+3V3` (`508.59 mm^2`) + `+8V_RAW` band (`180.63 mm^2`) |
| `dielectric 2` | Core `NP-155F` (`1/1OZ`) | 0.100 mm | — |
| `In2.Cu` | Signal (1 oz) | 0.030 mm | Routed signals (`136` track segments) |
| `dielectric 3` | Prepreg `7628*2` | 0.406 mm | Two `7628*1` (`0.203 mm`) sheets |
| `In3.Cu` | Signal (1 oz) | 0.030 mm | Routed signals (`69` track segments) |
| `dielectric 4` | Core `NP-155F` (`1/1OZ`) | 0.100 mm | — |
| `In4.Cu` | Power plane (1 oz) | 0.030 mm | Solid `GND` plane (`739.57 mm^2`), solid reference under U1 |
| `dielectric 5` | Prepreg `7628*1` | 0.203 mm | — |
| `B.Cu` | Copper (1 oz) | 0.035 mm | Signals, GND pour (`516.31 mm^2`), U1, J3, SW1/SW2, buck, supervisor, TP2–TP11, TP13 |

**Why 1.2 mm instead of 1.0 mm:** J1's two 1.2 mm unplated alignment pegs sit directly
above U1's pad-free centre on the opposite face. Heling's drawing specifies 0.8 mm
nominal peg depth, while LCSC's 3D STEP (`enclosure/mj56881.stl`) models the pegs
extending `1.00 mm` below the seating plane (`Z = -6.15` to `-7.15`). On a 1.0 mm
board, a 0.8 mm peg leaves only 0.20 mm nominal margin (comparable to PCB thickness
tolerance) and a 1.00 mm peg sits flush (`0.00 mm`) at U1's back face. On a **1.2 mm**
board, the pegs stay `0.40 mm` recessed nominally (`0.20 mm` even at the 1.00 mm STEP
depth), giving real clearance above U1.

## Rules and test changes from Rev G

No electrical netlist, schematic part, or component value changed from Rev G. The only
footprint change is shrinking test pads `TP1`–`TP13` from `1.0 x 1.0 mm` to
`0.8 x 0.8 mm` (`TestPoint.pretty/TestPoint_Pad_0.8x0.8mm.kicad_mod`). Every rule and
test change from Rev G (`hardware/CouplerTapG/`) is listed below with its reason:

| Area / Symbol | Rev G (4-layer) | Rev H (6-layer POFV) | Reason |
|---|---|---|---|
| Stackup & thickness (`layout.py`, `gen_pcb.py`) | 4 layers (`JLC04161H-7628`), `1.6 mm` (`1.59 mm`), HASL/default | 6 layers (`JLC061211-7628`), `1.2 mm` (`1.202 mm` nom.), ENIG, `POFV = True`, 1 oz inner copper (`0.030 mm` min finished) | Two inner signal layers (`In2.Cu`, `In3.Cu`) + free POFV via-in-pad on 6+ layers with ENIG; 1.2 mm clears MJ56881 pegs over U1; `JLC06121H-3313` is 0.5 oz only |
| Plane & routing layers (`PLANE_NETS`, `ROUTE_LAYERS`) | `In1.Cu` GND, `In2.Cu` `+3V3`/`+8V_RAW`; routed on `F.Cu, B.Cu` | `In4.Cu` GND, `In1.Cu` `+3V3`/`+8V_RAW`; routed on `F.Cu, In2.Cu, In3.Cu, B.Cu` | Dedicated solid `GND` plane on `In4.Cu` under U1/B.Cu and power plane on `In1.Cu`; `In2.Cu`/`In3.Cu` carry signals |
| Via capability floor (`JLC_MIN_VIA_DRILL`, `JLC_MIN_VIA_DIAMETER`) | `0.30 mm` drill / `0.45 mm` dia | `0.20 mm` drill / `0.35 mm` dia (`JLC_MIN_ANNULAR = 0.075 mm`) | JLCPCB 6-layer capability supports 0.15–0.20 mm drills and POFV free for 0.15–0.55 mm vias |
| Netclass vias (`NETCLASSES`) | Default `0.50/0.30`, Power/Vin/Plane `0.60/0.30` | Default `0.40/0.20`, Power/Vin `0.45/0.25`, Plane `0.40/0.20` | `0.40/0.20 mm` has `0.10 mm` annular ring so `hole_clearance >= 0.20 mm` holds at `0.10 mm` copper clearance; `0.45/0.25` keeps Power/Vin lower impedance |
| Via-to-pad solder-mask dam (`VIA_PAD_GAP`, `VIA_DAM_KEEPOUTS`, `.kicad_dru`) | `0.15 mm` target (`0.10 mm` floor, max 5 floor vias); DRU `physical_clearance >= 0.10 mm` to SMD pads | **Relaxed/removed when `POFV = True`**: `autorouter.via_in_pad=true`, `via_touching_pad=true`, `REPAIR_VIA_GROW=0.0`, `settle()` skipped, DRU mask-dam rule omitted | POFV vias are epoxy-filled and copper-capped inside/beside SMD pads, making open-via solder-mask dam rules obsolete |
| Fan-out & GND ties (`fan_out`, `GND_FIRST`, `GND_TIE_PADS`, `GND_TIE_VIA`) | `GND_FIRST=0`, 11 manual `GND_TIE_PADS`, `add_ground_ties()`, `0.45/0.30 mm` ties | `GND_FIRST=True`, `GND_TIE_VIA=(0.40, 0.20)`, centered POFV via-in-pad on mandatory/open pads; tight GND pads defer to `connect_ground()` | POFV allows via-in-pad without blocking outer routing corridors; deferring tight GND pads prevents keepouts from walling off U2/U3/U6 |
| Via keepouts (`autoroute` keepouts, `via_ok`) | 8-gon keepouts on `F.Cu, B.Cu` | 16-gon keepouts on all 4 signal layers (`F.Cu, In2.Cu, In3.Cu, B.Cu`); `via_ok` checks `hole_gap >= HOLE_CLEARANCE + 0.01` and `hole-to-hole >= 0.26` | Prevents Freerouting from clipping keepout corners or placing foreign vias with `< 0.20 mm` hole-to-pad clearance |
| Jack overhang & length (`JACK_X`, `BOARD_L_FINAL`, `J2_VIA_X`, `RAW_ISLAND`) | `JACK_X = 9.55 mm` (recessed), `BOARD_L_FINAL = 61.0 mm`, `J2_VIA_X = R(15.70)` | `JACK_X = 8.02 mm` (mouth overhangs `1.40 mm`), `BOARD_L_FINAL = 52.0 mm`, `J2_VIA_X = R(10.35)` | Flush jacks with enclosure end walls save ~3 mm of board length; `J2_VIA_X` moves into J2's pads (`R(10.35)`) and `RAW_ISLAND` bump covers F1-1 (`R(12.50)`) |
| Test pad footprint (`design.py`, `gen_footprints.py`, `tests/test_design.py`) | `TestPoint_Pad_1.0x1.0mm` | `TestPoint_Pad_0.8x0.8mm` (`TestPoint.pretty`) | Saves pad/courtyard area on the 52 mm board while remaining probeable; `test_design.py` updated for `CHANGES` and `TestPoint.pretty` |
| Stitching grid (`STITCH_PITCH`, `STITCH_GAP`, `STITCH_PITCH_IN_BAND`) | `1.0 / 1.0 / 2.0 mm` | `1.5 / 1.2 / 3.0 mm` | Coarser stitching over the solid `In4.Cu` GND plane reduces perforation of the `+8V_RAW` band on `In1.Cu` |
| Silkscreen placement (`layout.py`, `gen_pcb.py`) | `SILK_NAME = 1.5`, single-side TP fallback | `SILK_NAME = 1.05`, `LABELS` try preferred + fallback compass sides and `0/90` rotations | Fits all 22 labels without courtyard/pad overlap at `52.0 mm`; all labels still satisfy `>= 1.0 mm` height and `>= 0.15 mm` stem width |
| Panel grid & tabs (`panel.py`, `tests/test_panel.py`) | `1 x 6` grid, `TAB_KEEP_CLEAR_MM = 0.50` | `2 x 3` grid, `TAB_KEEP_CLEAR_MM = 0.30`, `TAB_PITCH_MM = 8.0`, 6-layer + Rev H title check | `2 x 3` fits compact 52 mm boards >= 70x70 mm; `0.30 mm` matches `EDGE_CLEARANCE` (compact parts sit 0.305–0.485 mm from edge), yielding 5 tabs/board (>= 3) |
| Fab export (`export_fab.py`, `inspect_pcb.py`) | 4 copper Gerbers (`F, In1, In2, B`), no `--board`/`--out`, no via fill/cap inspection | 6 copper Gerbers (`F, In1..In4, B`), `--board`/`--out`, exports `filled`, `capped`, and pad `corner_radius` | Exports and verifies all 6 copper layers, POFV attributes, and pad geometry |
| PCB & preview tests (`tests/test_pcb.py`, `test_preview_check.py`) | `test_four_layers_with_planes_inside`; `test_every_via_keeps_a_mask_dam_from_every_smd_pad` + mask-dam DRU test; `rect_circle_gap` bbox only | `test_six_layers_with_planes_inside` (checks 6 layers, thickness 1.2, ENIG, 35 um inner copper); `test_pofv_vias_are_filled_and_capped`; `test_different_net_via_to_pad_and_hole_clearances` (uses `corner_radius`); `test_drc_enforces_jlc_pofv_rules`; `test_preview_check.py` (with `PCBNEW_PYTHON` fallback, `JLC_PREVIEW_PENDING == frozenset()`) | Replaces obsolete 4-layer open-via mask-dam tests with 6-layer POFV, foreign copper/hole clearance (using true roundrect pad shape rather than bbox corners), 6-layer DRU checks, and verified JLC 2D placement preview checks |

## Pass-through (2 A)

`tools/pass_through.py` evaluates IPC-2221B temperature rise on the 6-layer
`JLC061211-7628` (1.2 mm) board (`tools/pass_through.py`):
- **Pass vias** (`0.70/0.40 mm` POFV, 20 um barrel plating, `0.0264 mm^2`, `0.78 mOhm`) and **F.Cu stub** (`0.70 mm x 35 um`, `0.0245 mm^2`):
  - Shared (1.0 A/contact): via **`+2.2 C`**, stub **`+2.5 C`** (limit `<= 10 C`).
  - One-contact fault (2.0 A): via **`+10.6 C`**, stub **`+12.0 C`** (limit `<= 20 C`; note MJ56881 is rated 1.5 A/contact).
- **`+8V_RAW` band on `In1.Cu`** (`30.45 mm` between J1/J2 vias, `6.4 mm` nominal, **`3.517 mm`** narrowest at `X = 28.3 mm`):
  - At **1 oz (`35.0 um`) model**: **`+4.1 C`** at 2 A (unperforated `+1.5 C`; min width `2.033 mm`, margin `+1.484 mm`; nominal R `2.34 mOhm`) — **PASS**.
  - At **conservative JLC 1 oz finished minimum (`30.0 um`, `--inner-um 30.0`)**: **`+5.2 C`** at 2 A (unperforated `+1.9 C`; min width `2.372 mm`, margin `+1.145 mm`; nominal R `2.73 mOhm`) — **PASS**.
  - At **JLC default 0.5 oz (`15.2 um`) inner copper**: **`+16.0 C`** at 2 A (unperforated `+6.0 C`; min width `4.681 mm`, margin `-1.164 mm`) — **FAIL**.
  - **Conclusion:** 0.5 oz inner copper is not enough; **1 oz inner copper (`JLC061211-7628`) is required**.

## Power

Unchanged electrically from Rev G (`tools/sim_buck.py`, `tools/sim_hotplug.py`):
TPS62933DRLR at 1.2 MHz (`RT` to GND, floating `EN`), `2.2 uH` `FTC303020D2R2MBCA`
(`Isat = 6 A >= ILIM_HS max 5.8 A`), `47k/15k` FB (`3.307 V`), `33 nF` soft-start
(`4.8 ms` typ), `47 uF/10 V` X5R 1206 C6 (`26.96 uF` nom / `21.57 uF` worst at
3.3 V), `SMF10A` TVS D3. Both `sim_buck.py` and `sim_hotplug.py` (44 branches, 196
Rev E measures) pass with only the 3 known datasheet-recommendation warnings.

## Labels and test pads

All silkscreen text uses embedded **Quicksand Bold** (`kotlin/app/src/main/res/font/quicksand_bold.ttf`)
at `1.05 mm` (measured capital height `1.029 mm`, stem width `0.1837 mm` >= JLC's
`1.0 mm` / `0.15 mm` minimums), exported as filled Gerber outlines (`G36*`).
Test pads are `0.8 x 0.8 mm`:

| Pad | Label | Net | Face |
|---|---|---|---|
| TP1 | TX0 | U0TXD | top |
| TP2 | RX0 | U0RXD | bottom |
| TP3 | 3V3 | +3V3 | bottom |
| TP4 | GND | GND | bottom |
| TP5 | VIN | VIN (protected) | bottom |
| TP6 | 5V | +5V_RLY | bottom |
| TP7 | TOK | TREAD_OK | bottom |
| TP8 | RGT | RELAY_GATE | bottom |
| TP9 | RSW | RELAY_SW | bottom |
| TP10 | TXG | TX_GATE | bottom |
| TP11 | TXD | TX_DRV | bottom |
| TP12 | NC | K1_NC_FB | top |
| TP13 | NO | K1_NO_FB | bottom |

## Enclosure

See `enclosure/DIMENSIONS.md`. Outer size: **`54.80 x 19.30 x 20.60 mm`**
(`21.787 cm^3`, **`-20.1%`** vs Rev G's `64.40 x 19.60 x 21.60 mm`, `27.265 cm^3`),
`0.8 mm` 45° outer chamfers, `0.3 mm` V-groove shadow-line parting seam, flush RJ45
mouths, flush pill-shaped USB-C slot (`R1.45` with `0.35 mm` bevel and `2.04 mm` bottom lip),
2.4 mm floor button bores/guide tubes, 35 x 6 mm FPC antenna pocket + W.FL pigtail groove
on `Y=0`, and merged inline LED1/LED2 light-pipe block.

## Regenerate and test

```bash
/usr/bin/python3 hardware/TreddyH/tools/design.py
/usr/bin/python3 hardware/TreddyH/tools/gen_footprints.py --check
/usr/bin/python3 hardware/TreddyH/tools/gen_pcb.py              # byte-for-byte from kicad/Treddy.routes.json
/usr/bin/python3 hardware/TreddyH/tools/export_fab.py --check
KIKIT_PATH=/tmp/kikit-1.8.1 /usr/bin/python3 hardware/TreddyH/tools/panel.py --check
/usr/bin/python3 hardware/TreddyH/tools/pass_through.py
/usr/bin/python3 hardware/TreddyH/tools/pass_through.py --inner-um 30.0
/usr/bin/python3 hardware/TreddyH/tools/sim_buck.py
/usr/bin/python3 hardware/TreddyH/tools/sim_hotplug.py
/usr/bin/python3 hardware/TreddyH/enclosure/sync_scad.py --check
/usr/bin/python3 hardware/TreddyH/enclosure/validate_enclosure.py
KIKIT_PATH=/tmp/kikit-1.8.1 PCBNEW_PYTHON=/usr/bin/python3 uvx --offline --with numpy --with pillow pytest -q -p no:cacheprovider hardware/TreddyH/tests
```

## Quote status and open risks

- **Live JLC quote & placement preview verified (`fab/quote/QUOTE.md`):**
  - **Order the 2 x 3 panel only (`Panel by Customer`, `Edge Rails/Fiducials = Added by Customer`):** single-board PCBA tooling rails collide with the flush `J1`/`J2` overhangs.
  - 2 x 3 panel (`76.6 x 125 mm`, 5 panels = 30 boards bare + 2 panels = 12 boards Standard PCBA Both Sides, `JLC061211-7628`, `1.2mm`, `Black`, `ENIG`, `1 oz` inner, `Epoxy Filled & Capped` free `$0.00`, `0.2mm/(0.3/0.35mm)` min via): **`$444.59`** (`$145.40` PCB incl. `$33.10` Black color fee + `$299.19` PCBA; **`$37.05`/assembled board** before shipping, plus 18 bare spares; selecting `Green` on the same files saves `$33.10` -> `$411.49` / `$34.29`/board).
  - All `46/46` BOM parts matched, in stock (`bom/JLC-STOCK-SNAPSHOT.json`), and confirmed (including `J3 C530612` with `$0.0300/pc` special component fee); all 16 `tools/jlc_preview_check.py` parts plus `J3`, `D6`, `L1`, `SW1`, `SW2` visual previews verified OK (`JLC_PREVIEW_PENDING` is empty).
- **Enclosure is modelled fit only:** component heights, W.FL pigtail bend, snap strength, `0.50 mm` lap flex, `0.40 mm` groove backing, and `usb_lid_tab()` pill arch fit have not been tested on a physical print.
- **RF detuning:** FPC antenna sits `0.2 mm` outside the board edge; an RSSI survey on built hardware is still needed.
- **Inherited Rev E/F/G items:** no schematic (netlist in Python), floating `U2` EN yield sensitivity to flux/conformal residue, B3U-1000P / USB-C shell pad drawing resolution notes, and firmware/bench/harness gates.
