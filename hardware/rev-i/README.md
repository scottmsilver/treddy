# Treddy board Rev I

**Status: HOLD. Not built, and there is no firmware port yet.** Do not place an order or charge a card without the owner's approval. Esp32Tap Rev E's bench results are for a different board and do not carry over. The JLCPCB quote in [`fab/quote/QUOTE.md`](fab/quote/QUOTE.md) was read-only (`cart == 0`, 0 blocked mutating requests).

**Treddy Rev I** returns from Rev H's 6-layer ENIG POFV dual-sided carrier to a **4-layer, single-sided (`F.Cu`-only), recessed-connector, Green + Lead-Free HASL** design at **90.0 x 18.2 x 1.6 mm**, sized for low-cost qty-5 single-PCB JLCPCB assembly with zero panels, zero bottom-side BOM assembly, and 10 Basic / value-merge BOM swaps (**44** unique LCSC lines).

## Summary vs. Treddy Rev H

| Parameter | Treddy Rev H | Treddy Rev I |
|---|---|---|
| Dimensions (mm) | `52.0 x 16.2 x 1.2` | `90.0 x 18.2 x 1.6` |
| Stackup | 6L `JLC061211-7628` (`1 oz` inner) | 4L `JLC04161H-7628` (`0.5 oz` inner / `1 oz` outer) |
| Finish / Mask / Vias | ENIG, Black, `POFV = True` (`0.35/0.20 mm`) | Lead-Free HASL, Green, open vias `POFV = False` (`0.50/0.30 mm` signal, `>= 0.10 mm` dam floor) |
| Assembly Sides | Double-sided (`F.Cu` + `B.Cu`, 2x3 panel) | **Single-sided `F.Cu`-only** (`79` parts + 3 fiducials; bare `TP1..TP13` on `B.Cu`), qty-5 single PCB |
| Connector Overhang | Flush (`1.40 mm` J3 overhang) | **Recessed `0.0 mm`** (`J1`, `J2`, `J3` inside board outline) |
| Unique BOM Lines | 46 (with swapped/Extended Rs/Cs/LEDs/Q/D) | **44** (24 Basic, 20 Extended; 10 verified Basic/merge swaps) |
| Enclosure (`mm`) | `54.80 x 19.30 x 20.60` (`21.79 cm^3`) | `92.80 x 21.30 x 17.10` (`33.80 cm^3`, flat `1.2 mm` floor) |
| Live Qty-5 JLC Quote | Not quoted | **$196.16** (`$13.20` PCB + `$182.96` Standard PCBA, **`$39.23/bd`** before shipping) |

## Stackup & Pass-Through Power Architecture

Rev I uses `JLC04161H-7628` (`1.6 mm`, `35.0 um` outer Cu, `15.2 um` inner Cu):

| Layer | Cu Weight | Assignment | Thermal Margin @ 2 A (`pass_through.py`) |
|---|---|---|---|
| `F.Cu` | `1 oz` (`35 um`) | Signals, all `79` placed components, `GND` pour | — |
| `In1.Cu` | `0.5 oz` (`15.2 um`) | Solid `GND` plane (`11.787 mm` narrowest at `X = 11.05 mm`) | **+2.2 C** (`4.38 mOhm`, margin `+7.106 mm`) |
| `In2.Cu` | `0.5 oz` (`15.2 um`) | Solid `+3V3` plane | — |
| `B.Cu` | `1 oz` (`35 um`) | Signals, bare `TP1..TP13`, North-edge `+8V_RAW` bus bar (`Y = 0.30..2.35 mm`, `1.579 mm` narrowest at `X = 73.1 mm`) | **+3.1 C** (`15.69 mOhm`, margin `+0.798 mm`) |

- `J1`/`J2` pass-through vias (`0.70/0.40 mm`, `20 um` plating): shared `1.0 A` **+2.2 C** via / **+2.5 C** stub; single contact `2.0 A` **+10.6 C** via / **+12.0 C** stub (limit `<= 10 C` shared / `<= 20 C` single).
- DRC (`kicad-cli pcb drc`): **`0 violations, 0 unconnected`**, `0` vias moved off a pad.

## BOM & Live JLCPCB Quote Highlights

- Ten BOM optimizations in [`tools/design.py`](tools/design.py) bring the BOM to **44 unique LCSC lines** (**24 Basic**, **20 Extended**) while preserving Rev E/G electrical behavior (`sim_buck.py` updated to `C1532` `22 nF` -> `tSS = 3.2 ms` typ / `2.708 ms` min; `sim_hotplug.py` & `mlcc_bias.py` PASS).
- Live read-only Camoufox quote (`fab/quote/QUOTE.md`) matched **44 / 44** BOM parts in stock (lowest stock: `J3 C530612` = 1,471; `U1 C2980299` = 2,307).
- `U1` (`ESP32-S3-MINI-1U-N8`, `C2980299`) is flagged **`Standard Only`** by JLCPCB, switching Top-side PCBA automatically from Economic to **Standard PCBA** (`$182.96` + `$13.20` PCB = **`$196.16`** for 5 boards, **`$39.23 / board`** before shipping; 4L `Tented` is disabled and `Plugged` vias are `$0.00`). Because `J1`/`J2`/`J3` sit recessed (`0.0 mm`), JLCPCB's edge-rail expansion for Standard PCBA (`90 x 70.2 mm`) does not collide with overhanging connectors.
- All 2D preview placements (`fab/quote/preview/`) passed visual inspection across all 23 orientable/swapped refs with zero rotation/offset changes needed (`REV_I_PREVIEW_VERIFIED` populated, `JLC_PREVIEW_PENDING` empty).

## Key Files & Reproduction Gates

- Parts and circuit: [`tools/design.py`](tools/design.py), on top of [`tools/compact_parts.py`](tools/compact_parts.py) (Rev E's circuit in smaller packages, from the unbuilt Rev F)
- PCB & fab generator: [`tools/gen_pcb.py`](tools/gen_pcb.py), [`tools/layout.py`](tools/layout.py), [`tools/export_fab.py`](tools/export_fab.py)
- Simulations & thermal check: [`tools/sim_buck.py`](tools/sim_buck.py), [`tools/sim_hotplug.py`](tools/sim_hotplug.py), [`tools/pass_through.py`](tools/pass_through.py)
- Enclosure & offline 3D viewer: [`enclosure/treddy_case.scad`](enclosure/treddy_case.scad), [`enclosure/DIMENSIONS.md`](enclosure/DIMENSIONS.md), [`fab/Treddy-3d-viewer.html`](fab/Treddy-3d-viewer.html)
- Tests & quote: [`tests/`](tests/), [`fab/quote/QUOTE.md`](fab/quote/QUOTE.md)

```bash
cd hardware/rev-i
/usr/bin/python3 tools/gen_pcb.py            # rebuild byte-identical PCB from pinned route
python3 tools/pass_through.py                  # B.Cu +8V_RAW & In1.Cu GND ampacity check
python3 tools/export_fab.py --check            # verify fab/ matches board & BOM
/usr/bin/python3 enclosure/sync_scad.py --check
/usr/bin/python3 enclosure/validate_enclosure.py
pytest tests
```
