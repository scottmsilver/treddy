# Board bring-up instrument

Firmware for the first power-on of an assembled Esp32Tap Rev E board, on the
bench. It is not the product firmware. It takes one-line commands on the
board's USB port, does one primitive measurement per command, and replies with
raw numbers. The test plan and every limit live in `../../../hardware/rev-e/tools/bringup.py`.

**Bench only. Never connect a treadmill while this firmware is on the board:**
it closes the relay and drives the motor serial line on command.

## Build

From `firmware/` (the build reaches `components/flash_pace/` there):

```bash
docker run --rm -v "$PWD":/firmware -w /firmware/experiments/board_bringup espressif/idf:release-v5.5 \
  bash -lc 'idf.py build && cd build && esptool.py --chip esp32s3 merge_bin \
            -o board_bringup_merged.bin @flash_args'
```

Flash erases are paced by `components/flash_pace`, as in the product (bd
precor-9_3x-dh2); `id` reports `flash_pace=1`. For the unpaced control, add
`-e NO_FLASH_PACE=1` and build into another directory (`idf.py -B build_nopace
build`). On board 1 the control chattered or opened the relay on 20
back-to-back sector writes and on one 64 KB erase; the paced build held through
both and through 500 writes.

## Flash and run

The USB port carries data only; the board must be powered from the bench
supply (8 V, current limit 150 mA) before it appears on USB.

```bash
python3 -m esptool --chip esp32s3 -p PORT write_flash 0x0 build/board_bringup_merged.bin
python3 ../../../hardware/rev-e/tools/bringup.py --port PORT
```

If the board does not enter the bootloader by itself, hold BOOT (SW2), tap
RESET (SW1), release BOOT.

## Commands

Reply is `OK key=value ...` or `ERR reason`. `watch` also prints `EVT` lines.

| Command | Does |
|---|---|
| `id` | chip, flash size, reset reason, MAC |
| `in` | the input pins as they are |
| `out [cmd=] [pulse=] [txen=] [led=]` | set outputs, then report inputs |
| `off` | everything off, then report inputs |
| `pickup first=pulse\|cmd [lead_ms=]` | close the relay and time both contacts |
| `release by=pulse\|cmd` | open the relay and time both contacts |
| `hold ms=` | count relay feedback edges for a while |
| `edges n=` | emit n bare edges on `RELAY_PULSE`, count feedback edges |
| `flash n= [gap_ms=]` | erase and program a 4 KB sector n times, count feedback edges and paced erases |
| `erase n=` | one erase call over n sectors (as OTA or a format does), count feedback edges and paced erases |
| `uart n=` | send n bytes out `ESP_TX`, count them back on both taps |
| `watch ms=` | report input changes until the time is up or a byte arrives |
| `scan` | Wi-Fi scan: number of networks and strongest signal |
| `ap v=1\|0` | open access point `treddy-bringup` on or off |
| `reboot` | everything off, then restart |

Feedback edges are counted by hardware counters, so a relay that lets go while
the processor is held off by a flash operation is still seen.

If no command arrives for 30 s the firmware switches the relay command, the
pulses and the transmitter off by itself, so a crashed script or a pulled cable
cannot leave the relay closed. The script keeps the board awake while it waits
for a person. `in`, `out` and `off` also report what the firmware is driving
(`o_cmd`, `o_pulse`, `o_txen`).

## What has and has not been checked

The plan's judgement is tested against a simulated board
(`../../../hardware/rev-e/tests/test_bringup.py`): a healthy board passes and each listed fault fails
the check meant for it. The firmware builds, and in the emulator every command
except the two radio ones (`scan`, `ap`; the emulator has no radio) answers, the idle switch-off fires after 30 s of silence, the keepalive holds
it off, and an abandoned `watch` is cleaned up. The emulator has no board
behind the pins, so no reading there means anything.

On the bench, Rev E board 1 (2026-11-28): identity, inputs, interlocks, timing,
hold and the radio-off flash checks have run; the readings are in the board's
bring-up record.
