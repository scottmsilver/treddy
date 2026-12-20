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

/// Event-synchronized race window for the paths that take `guarded` to decide
/// with a clock reading. While armed for a thread, that thread stops right
/// BEFORE it takes `guarded` (after `program`, when it holds one) and waits
/// (bounded) until the serial engine has stamped a complete console frame
/// newer than the reading it passes in, then counts it. A decision time
/// sampled before `guarded` would therefore be older than the frame, and the
/// test can assert the interleaving really happened (`raced`).
///
/// Two arming points: the shim's own thread (its Treddy/FTMS writes), or the
/// interval executor's thread (its tick, precor-9_3x-7cw9 R4-2). Only the
/// armed thread is affected. Test image only.
static RACE_THREAD: std::sync::Mutex<Option<std::thread::ThreadId>> = std::sync::Mutex::new(None);
static EXECUTOR_THREAD: std::sync::Mutex<Option<std::thread::ThreadId>> = std::sync::Mutex::new(None);
static RACED: std::sync::atomic::AtomicU32 = std::sync::atomic::AtomicU32::new(0);
/// The program-lock reading of the most recent armed window that held the
/// program lock (`None` since arming). A test compares the program's clock
/// against it. A mutex, not an atomic: the Xtensa target has no 64-bit ones.
static RACE_PROGRAM_AT: std::sync::Mutex<Option<i64>> = std::sync::Mutex::new(None);
/// Bound on one window. Every armed caller is a WDT-supervised task (the shim
/// and the executor, `CONFIG_ESP_TASK_WDT_TIMEOUT_S = 2`), and the window
/// feeds the watchdog while it polls, so a frame that never arrives ends as
/// `raced` not counting, never as a watchdog panic. The bound also stays
/// under half the 2 s budget, so the caller's work after the window keeps
/// its own share even where a feed would not register.
const RACE_WAIT_MS: u32 = 1000;
const RACE_POLL_MS: u32 = 5;
const _: () = assert!(RACE_WAIT_MS <= 2000 / 2);

/// Which thread a `QT treddy_race` arms.
#[derive(Clone, Copy, PartialEq, Eq)]
pub enum RaceTarget {
    Off,
    /// The calling thread (the shim).
    Caller,
    /// The interval executor's thread.
    Executor,
}

/// The executor records its thread once at start so the shim can arm it.
pub fn register_executor_thread() {
    *crate::context::lock(&EXECUTOR_THREAD) = Some(std::thread::current().id());
}

/// Arm or disarm. Returns the windows in which a newer frame was observed
/// since the previous call, and the last program-lock reading recorded.
pub fn set_treddy_race(target: RaceTarget) -> (u32, Option<i64>) {
    let mut slot = crate::context::lock(&RACE_THREAD);
    let raced = RACED.swap(0, Ordering::AcqRel);
    let at = crate::context::lock(&RACE_PROGRAM_AT).take();
    *slot = match target {
        RaceTarget::Off => None,
        RaceTarget::Caller => Some(std::thread::current().id()),
        RaceTarget::Executor => *crate::context::lock(&EXECUTOR_THREAD),
    };
    (raced, at)
}

/// Called right before the caller takes `guarded`. `t0` is the latest clock
/// reading the caller already holds: its program-lock reading when
/// `program_at`, otherwise one taken just before this call.
pub fn treddy_race_window(t0: safety_core::units::Micros, program_at: bool) {
    let armed = *crate::context::lock(&RACE_THREAD) == Some(std::thread::current().id());
    if !armed {
        return;
    }
    if program_at {
        *crate::context::lock(&RACE_PROGRAM_AT) = Some(t0.get());
    }
    let mut waited = 0;
    while waited < RACE_WAIT_MS {
        let newer = {
            let g = crate::context::lock(&crate::CTX.guarded);
            g.controller
                .last_complete_console_frame_at()
                .is_some_and(|ts| ts > t0)
        };
        if newer {
            RACED.fetch_add(1, Ordering::AcqRel);
            return;
        }
        crate::hal::wdt::feed();
        crate::tasks::delay_ms(RACE_POLL_MS);
        waited += RACE_POLL_MS;
    }
}

/// The instant the running program's clock read zero (`loop_start` plus the
/// accumulated pause), found exactly from the public `live_elapsed`: the
/// first instant it reads `k` seconds is `epoch + k s`. `None` unless the
/// program is running and unpaused, or if the current interval would clamp
/// the search. The caller holds the program lock.
pub fn program_epoch(
    p: &program_core::ProgramState,
    now: safety_core::units::Micros,
) -> Option<i64> {
    use safety_core::units::Micros;
    const SEC: i64 = 1_000_000;
    if !p.running() || p.paused() {
        return None;
    }
    let k = p.live_elapsed(now).1 + 1;
    let reaches = |t: i64| p.live_elapsed(Micros::new(t)).1 >= k;
    let (mut lo, mut hi) = (now.get(), now.get() + 2 * SEC);
    if reaches(lo) || !reaches(hi) {
        return None;
    }
    // Invariant: !reaches(lo) && reaches(hi).
    while hi - lo > 1 {
        let mid = lo + (hi - lo) / 2;
        if reaches(mid) {
            hi = mid;
        } else {
            lo = mid;
        }
    }
    Some(hi - k * SEC)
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
