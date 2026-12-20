//! `qemu-test`-only harness surface.
//!
//! Compiled ONLY under the `qemu-test` cargo feature. A cfg'd-out module is
//! never compiled at all, so the production binary provably contains none of
//! these strings — including panic-location strings, which a
//! `if cfg!(...)`-style gate would still emit. S6
//! (`test_s6_production_image_has_no_test_surface`) asserts exactly that, with
//! the test image as the positive control.
//!
//! A test image logs a "QEMU-TEST build" banner at boot so it can never be
//! mistaken for production. NEVER flash a test image to hardware.
//!
//! # Why this exists (proven QEMU ground truth)
//!
//! * The pinned esp-QEMU 9.2.2 hard-wires uart0->serial0 and uart1->serial1;
//!   UART2 has NO chardev and cannot be wired by any mechanism, so the
//!   motor-tap port is remapped to UART0 RX here.
//! * The esp32s3 GPIO model is a stub with ZERO drivable inputs: `GPIO_IN`
//!   always reads 0, so K1 feedback / TREAD_OK / VBUS need the scripted model.
//!
//! The shim only FEEDS the production code paths. It provides no way to bypass
//! clamps, console freshness, gap qualification, or feedback qualification —
//! production semantics are not weakened.

pub mod ext;
pub mod motor_tap;
pub mod safety_io;
pub mod shim_task;

pub use motor_tap::QemuTestMotorTap;
pub use safety_io::{K1Mode, QemuTestSafetyIo};
pub use shim_task::run;

use safety_core::FixedStr;
use std::sync::atomic::{AtomicBool, Ordering};

static EXECUTOR_HELD: AtomicBool = AtomicBool::new(false);

pub fn set_executor_held(held: bool) {
    EXECUTOR_HELD.store(held, Ordering::Release);
}

pub fn executor_held() -> bool {
    EXECUTOR_HELD.load(Ordering::Acquire)
}

/// Test image only: withhold the serial engine's VOLUNTARY entry-gap
/// observation, so an emulate entry stays in ENTRY_WAIT_GAP and a scenario
/// can land a console press inside the entry window deterministically (safety
/// sweep M5). Like the precharge and exit-frame interlocks it gates only the
/// voluntary observation: the controller's own 1 s entry-gap deadline still
/// fires and aborts the entry without moving K1.
static ENTRY_GAP_HELD: AtomicBool = AtomicBool::new(false);

pub fn set_entry_gap_held(held: bool) {
    ENTRY_GAP_HELD.store(held, Ordering::Release);
}

pub fn entry_gap_held() -> bool {
    ENTRY_GAP_HELD.load(Ordering::Acquire)
}

/// Milliseconds a Treddy write sleeps between sampling the clock and taking
/// the locks (`ble::treddy`), so a test can make a console frame land inside
/// that window deterministically instead of by host-load luck. Test image only.
static TREDDY_RACE_MS: std::sync::atomic::AtomicU32 = std::sync::atomic::AtomicU32::new(0);

pub fn set_treddy_race_ms(ms: u32) {
    TREDDY_RACE_MS.store(ms, Ordering::Release);
}

/// Called by the Treddy write path right after it samples `now`.
pub fn treddy_race_window() {
    let ms = TREDDY_RACE_MS.load(Ordering::Acquire);
    if ms != 0 {
        crate::tasks::delay_ms(ms);
    }
}

/// Raw console print with NO `ESP_LOG` decoration — the exact equivalent of
/// the C++ shim's `std::printf`.
///
/// THROUGH NEWLIB'S `printf`, THE SAME LOCKED `stdout` EVERY LOG LINE TAKES
/// (`esp_log_write` -> `vprintf`), so a shim line and a log line from another
/// task can never land inside each other (bd dwbn). It used `esp_rom_printf`,
/// which writes UART0 byte by byte with no lock: on two cores the bytes
/// interleaved ("QTAUDIT 664 compleW (34558) httpd_ws: ...", "E (10083)
/// opencoQTAUDIT 181 res.emac: ..."), so the harness lost whole lines — a
/// QTSTATE reply that no longer parsed, a refusal line wait_log never matched.
///
/// No `ESP_LOG` framing either way: the harness's `QTAUDIT (\d+) (.*)$`
/// captures to end-of-line, so a colour-reset suffix would corrupt every
/// event text it compares. (Rust `println!` stays out: see `crate::log`.)
pub fn qt_print(line: &str) {
    let mut bytes = [0u8; 257];
    let n = core::cmp::min(line.len(), 256);
    bytes[..n].copy_from_slice(&line.as_bytes()[..n]);
    bytes[n] = 0;
    // SAFETY: `bytes` is NUL-terminated within its own length and lives on
    // this stack frame for the whole call. It is passed as the ARGUMENT to a
    // literal "%s\n" format, so line content can never be interpreted as a
    // format string.
    unsafe {
        esp_idf_sys::printf(c"%s\n".as_ptr(), bytes.as_ptr() as *const core::ffi::c_char);
    }
}

/// Render `format_args!` into a stack buffer and `qt_print` it. No allocation.
pub fn qt_fmt(args: core::fmt::Arguments<'_>) {
    use core::fmt::Write as _;
    let mut buf = FixedStr::<256>::new();
    let _ = buf.write_fmt(args);
    qt_print(buf.as_str());
}

#[macro_export]
macro_rules! qt {
    ($($arg:tt)*) => {
        $crate::qemu_test::qt_fmt(format_args!($($arg)*))
    };
}
