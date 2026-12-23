# Treddy

> A 2005 treadmill that listens when you talk to it.

A small ESP32-S3 board sits between the console and motor controller of a Precor 9.31 treadmill. An Android tablet on the console drives it over Bluetooth, with an AI coach (Gemini), voice control and workouts drawn as mountain trails. Zwift and fitness watches see it as a modern smart treadmill.

<img src="docs/screenshots/ridgeline-hud.jpg" width="820" alt="The Ridgeline HUD: the workout's route switchbacks up a real mountain photo, with floating glass instruments">

*The Ridgeline HUD: your workout drawn as a trail up a real mountain. The switchbacks tighten with the grade, and the strip on the right shows what's coming and when.*

## What it does

<img src="docs/screenshots/ridgeline-trail-detail.jpg" width="700" alt="Detail: the interval route climbing the ridgeline, with grade/speed chips at each transition">

- **Voice and AI coach.** Say "Hey Treddy", then "set speed to 5" or "give me a 20-minute hill workout".
- **Workouts, run history and profiles**, stored on the tablet.
- **Bluetooth fitness apps** can read and set speed and incline (FTMS).
- **Heart rate** from a Bluetooth strap.

<img src="docs/screenshots/android-lobby.png" width="700" alt="Lobby screen on Android tablet">

> **Status:** a personal project, built and in use on one treadmill. It is not a certified safety device. What has and hasn't been proven is in the board's [README](hardware/rev-e/README.md).

## How it fits together

```
Console ──> Treddy board ──> Motor controller
                 │ Bluetooth
                 ├── Android tablet (direct, or over Wi-Fi to a Raspberry Pi BLE bridge)
                 └── Zwift, watches
```

A relay passes the console straight through until the board takes over. Belt safety runs on the board, so it doesn't depend on the tablet. The treadmill's own safety key always stays in charge.

## What's in the repo

| Path | What |
|---|---|
| [`hardware/rev-e/`](hardware/rev-e/README.md) | The current board (Rev E) |
| [`firmware/`](firmware/README.md) | Its firmware (Rust, Bluetooth-only) |
| [`kotlin/`](kotlin/) | The Android app |
| [`tools/`](tools/) | Training and evaluation for the on-device voice models |
| [`hardware/rev-i/`](hardware/rev-i/README.md), [`rev-f/`](hardware/rev-f/README.md), [`cost-study/`](hardware/cost-study/PARETO.md) | In progress: a much smaller next board |
| [`ARCHIVE.md`](ARCHIVE.md) | Where the older Raspberry Pi version, iOS app and hat went |

The serial protocol turned out to be plain text with its polarity flipped. [How it was decoded](firmware/captures/RS485_DISCOVERY.md).

## Build

```bash
make test        # firmware host tests
make board-test  # board design tests
make tools-test  # firmware tool, bridge and update tests
make app-test    # Android unit tests
make firmware    # hardware firmware image (Docker)
```

Read the board's [status and safety holds](hardware/rev-e/README.md) before building or connecting one. More for contributors: [CLAUDE.md](CLAUDE.md)

## License

MIT
