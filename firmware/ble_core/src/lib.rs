/*!
 * ble_core — the BLE **protocol** tier: FTMS (Fitness Machine Service) wire
 * encoding, Heart Rate Measurement parsing, and the unit conversion between
 * what BLE speaks (km/h, percent) and what the belt speaks (tenths of mph,
 * half-percent).
 *
 * ## What the encodings must match
 *
 * What already-paired phones expect (Zwift/QZ/Garmin/Apple Watch) and what
 * real chest straps send. The vectors in `tests/ftms_protocol.rs` and
 * `tests/hr_measurement.rs` pin it, **including the lossy behaviour** (the
 * truncating mph->km/h divide that makes 12.0 mph encode as 1930 and not the
 * 1931 the Speed Range characteristic advertises; the uint24 distance field
 * that drops the top byte of a u32).
 *
 * The radio work is NimBLE and lives in the firmware crate. Nothing in here
 * knows a radio exists.
 * ## Structural guarantees, the same three `safety_core` and `program_core` carry
 *
 *  * `#![no_std]` outside `cfg(test)` and `alloc` is never named, so an
 *    allocation in an encode or a parse is a COMPILE ERROR. On a 512 KB part a
 *    notify path that allocates once per second, per subscriber, is a slow
 *    leak with a reboot at the end of it — and a reboot drops the relay
 *    mid-run. Every encoder here returns a fixed-size array or a
 *    `[u8; N]`-backed value with a length.
 *  * `#![forbid(unsafe_code)]` — enforced, not asserted: `unsafe` cannot be
 *    re-enabled by an inner `allow`, and `tools/check_unsafe_budget.py` fails
 *    the build if this line goes missing or an `unsafe` token appears.
 *  * The belt-facing output of a Control Point write is `safety_core`'s
 *    `SpeedTenths` / `InclineHalfPct`, the SAME newtypes
 *    `SafetyController::command_motion` takes. A BLE peer's number cannot
 *    reach the belt in the wrong unit because there is no other way to spell
 *    the value.
 *
 * ## What this crate deliberately does NOT do
 *
 * **It does not touch the belt, and it does not clamp.** [`ftms::CpEffect`] is
 * a description of what the peer asked for, in belt units. Turning that into
 * motion is `treddy/src/control.rs`'s job — THE ONE PATH TO THE BELT — which
 * owns the lease, the clamps and the auto-emulate policy that every
 * surface goes through. A clamp here would be a SECOND opinion about what is safe, and
 * two opinions that agree today are the thing `control.rs`'s own header
 * warns about. An out-of-range Control Point write converts faithfully,
 * is REFUSED by the controller, and the refusal is reported back to the peer
 * as `RESULT_INVALID_PARAM` (speed) — or, for incline above 15%, CLAMPED to
 * 15% by `control::command_ble` and answered SUCCESS, an
 * owner decision. See [`ftms::CpEffect`] for the full argument.
 *
 * **It does not advertise, connect, pair, or notify.** None of that is
 * verifiable without a radio, and QEMU has none. Bead precor-9_3x-l0h names
 * every item that stays unproven until a board exists — including whether
 * NimBLE's runtime heap cost fits, which is unmeasured.
 *
 * ## Module map
 *
 * - [`treddy`]: `TRDY-GATT v1` binary protocol (state frame, control/stop
 *   commands, bulk stream, staged program CRC-16, and pure-Rust SHA-256 /
 *   HMAC / CRC-32 for BLE OTA).
 * - [`ftms`]: Fitness Machine Service (`0x1826`) characteristic encoders and
 *   total Control Point parser yielding [`ftms::CpEffect`].
 * - [`hrm`]: Heart Rate Service (`0x180D`) measurement parser.
 * - [`peer`], [`scan`], [`backoff`]: bounded BLE peer identity/NVS codec,
 *   HRM scan list, and reconnect backoff ladder.
 */

#![cfg_attr(not(test), no_std)]
#![forbid(unsafe_code)]

pub mod backoff;
pub mod ftms;
pub mod hrm;
pub mod peer;
pub mod scan;
pub mod treddy;
