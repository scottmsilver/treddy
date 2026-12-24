/*!
 * safety_core — portable Treddy safety core.
 *
 * Structural guarantees this crate carries:
 *
 *  * `#![no_std]` outside `cfg(test)` and `alloc` is never named, so a heap
 *    allocation anywhere in the serial read path or the emulate cycle is a
 *    COMPILE ERROR rather than a code-review catch.
 *  * `#![forbid(unsafe_code)]` — every invariant here is checked.
 *  * Newtyped units (`SpeedTenths` vs `SpeedHundredths` vs `Mph`,
 *    `InclineHalfPct`, `Micros` vs `Millis`) so unit confusion cannot compile.
 *  * `Phase`/`TransferPhase`/`Lease` sum types so a stale transfer deadline or
 *    a half-cleared lease is unrepresentable rather than "remember to clear it".
 *
 * What the type system does not give, and what therefore rests on the host
 * tests and the QEMU harness: relay entry/exit ordering, the 10 ms feedback
 * qualification window, fail-closed on unknown feedback, the exact deadlines,
 * and the clamps. See README.md §"honest limits".
 *
 * ## Module map
 *
 * - [`safety`]: authoritative [`safety::SafetyController`], normative deadlines
 *   ([`safety::constants`]), and the sub-millisecond [`safety::feedback_window`].
 * - [`cycle`]: 14-key synthesized console burst loop ([`cycle::EmulationCycle`])
 *   and 3-hour inactivity timeout.
 * - [`liveness`]: clock- and edge-bounded 1 kHz `RELAY_PULSE` charge-pump
 *   budget ([`liveness::PulseBudget`]).
 * - [`kv`] & [`parse_buf`]: `[key:value]` wire codec, hex speed/incline codecs,
 *   console-takeover predicate ([`kv::console_value_changed`]), and
 *   self-healing streaming [`parse_buf::ParseBuf`].
 * - [`key_cache`]: owned last-seen console `hmph`/`inc` cache for takeover
 *   detection.
 * - [`observe`]: passive lock-free motor-tap seqlock ([`observe::ObsCell`]).
 * - [`hal`]: portable hardware-abstraction traits (`SafetyIo`, `SerialIn`,
 *   `SerialOut`, `DelayUs`).
 * - [`units`], [`fixed_str`], [`ring`]: newtyped physical/time units,
 *   stack-only [`FixedStr`], and fixed-capacity [`ring::RingBuffer`].
 */

#![cfg_attr(not(test), no_std)]
#![forbid(unsafe_code)]
#![allow(clippy::needless_range_loop)]

pub mod cycle;
pub mod fixed_str;
pub mod hal;
pub mod key_cache;
pub mod kv;
pub mod liveness;
pub mod observe;
pub mod parse_buf;
pub mod ring;
pub mod safety;
pub mod units;

pub use fixed_str::FixedStr;
pub use units::*;
