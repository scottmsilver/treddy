//! Logging — `ESP_LOG`, deliberately NOT `println!`.
//!
//! Two reasons, both load-bearing:
//!
//! 1. It is what the C++ producer sites do (`ESP_LOGI` -> `ets_printf` ->
//!    UART0, bypassing the VFS), and the QEMU harness greps those exact lines.
//! 2. Rust `println!` PANICS on the first print under esp-QEMU: IDF defaults
//!    to `CONFIG_ESP_CONSOLE_SECONDARY_USB_SERIAL_JTAG=y`, that peripheral is
//!    unemulated, the VFS write returns 0 bytes, and std turns that into
//!    "failed printing to stdout: Success (os error 0)" — a 31,688-line boot
//!    loop. `CONFIG_ESP_CONSOLE_SECONDARY_NONE=y` is set as belt-and-braces.
//!
//! Rendering goes into a stack `FixedStr<192>` via `core::fmt::Write`, so the
//! log path allocates nothing.

use safety_core::FixedStr;
use std::sync::atomic::{AtomicBool, AtomicU32, Ordering};
use std::sync::Mutex;

// The pure ring (no FFI, host-testable): the Treddy LogJson read returns what
// every line below also leaves behind.
#[path = "logring.rs"]
mod ring;
pub use ring::Cursor as LogCursor;
pub use ring::FlightEvent;

/// Which source this image was built from: the commit that last changed the
/// firmware, with `-dirty` if it was built from uncommitted edits. `tools/build.sh`
/// exports it at COMPILE time (the image build is reproducible, so it must be a
/// function of the source, not a date). Reported in LogJson's `build` and seeded
/// into the log ring.
pub const BUILD_ID: &str = match option_env!("ESP32TAP_BUILD_ID") {
    Some(id) => id,
    None => "unstamped",
};

/// The running image's own fingerprint: the ELF SHA-256 IDF embeds in it. The
/// updater reads the same bytes from the `.bin`, so it can tell exactly which
/// image is running, whatever `BUILD_ID` says.
pub fn elf_sha256() -> [u8; 32] {
    // SAFETY: takes no arguments and returns the running image's `'static`
    // application descriptor, never null; the array is copied out.
    unsafe { (*esp_idf_sys::esp_app_get_description()).app_elf_sha256 }
}

static RING: Mutex<ring::LogRing> = Mutex::new(ring::LogRing::new());
static FLIGHT: Mutex<ring::FlightRing> = Mutex::new(ring::FlightRing::new());
static SEEDED: AtomicBool = AtomicBool::new(false);
/// Lines not recorded because the ring's lock was busy. A logger must never
/// wait on a reader, least of all inside the safety loop, so it drops and
/// counts instead.
static DROPPED: AtomicU32 = AtomicU32::new(0);
static FLIGHT_DROPPED: AtomicU32 = AtomicU32::new(0);

/// Name for an `esp_reset_reason_t`, so a boot that was a panic or a watchdog
/// reads as one rather than as a number.
fn reset_reason_name(r: u32) -> &'static str {
    use esp_idf_sys as s;
    if r == s::esp_reset_reason_t_ESP_RST_POWERON {
        "power-on"
    } else if r == s::esp_reset_reason_t_ESP_RST_EXT {
        "external pin"
    } else if r == s::esp_reset_reason_t_ESP_RST_SW {
        "software restart"
    } else if r == s::esp_reset_reason_t_ESP_RST_PANIC {
        "panic"
    } else if r == s::esp_reset_reason_t_ESP_RST_INT_WDT {
        "interrupt watchdog"
    } else if r == s::esp_reset_reason_t_ESP_RST_TASK_WDT {
        "task watchdog"
    } else if r == s::esp_reset_reason_t_ESP_RST_WDT {
        "other watchdog"
    } else if r == s::esp_reset_reason_t_ESP_RST_DEEPSLEEP {
        "deep sleep"
    } else if r == s::esp_reset_reason_t_ESP_RST_BROWNOUT {
        "brownout"
    } else {
        "other"
    }
}

/// Seed the ring with the two facts a bug report needs first: why the device
/// last restarted and which build is running. Done lazily, on the first line
/// logged (which is boot), so `main` needs no hook.
fn seed_once() {
    if SEEDED.swap(true, Ordering::AcqRel) {
        return;
    }
    // SAFETY: `esp_reset_reason` takes no arguments and only reads the reset
    // cause the ROM recorded at boot.
    let reason = unsafe { esp_idf_sys::esp_reset_reason() };
    let mut r = RING.lock().unwrap_or_else(|e| e.into_inner());
    let mut buf = FixedStr::<96>::new();
    {
        use core::fmt::Write as _;
        let _ = write!(buf, "reset reason: {} ({})", reset_reason_name(reason), reason);
    }
    r.push_line(buf.as_str());
    let mut buf = FixedStr::<96>::new();
    {
        use core::fmt::Write as _;
        let _ = write!(buf, "build id: esp32tap {BUILD_ID}");
    }
    r.push_line(buf.as_str());
    drop(r);
    let mut f = FLIGHT.lock().unwrap_or_else(|e| e.into_inner());
    f.push(0, FlightEvent::Boot { reason: reason as u8 });
}

/// Current monotonic time in deciseconds (0.1 s resolution).
pub fn now_ds() -> u32 {
    (crate::CTX.clock.now().get().max(0) / 100_000) as u32
}

/// Compact 1-byte code for `SafeMode` in binary flight-recorder events.
pub fn safe_mode_code(m: safety_core::safety::controller::SafeMode) -> u8 {
    use safety_core::safety::controller::SafeMode;
    match m {
        SafeMode::Proxy => 0,
        SafeMode::EntryWaitGap => 1,
        SafeMode::EntryWaitFeedback => 2,
        SafeMode::Emulating => 3,
        SafeMode::ExitWaitGap => 4,
        SafeMode::ExitWaitFeedback => 5,
    }
}

/// Record one compact binary flight event without ever blocking a caller.
pub fn record_flight(ev: FlightEvent) {
    seed_once();
    let t_ds = now_ds();
    match FLIGHT.try_lock() {
        Ok(mut f) => f.push(t_ds, ev),
        Err(std::sync::TryLockError::Poisoned(e)) => e.into_inner().push(t_ds, ev),
        Err(std::sync::TryLockError::WouldBlock) => {
            FLIGHT_DROPPED.fetch_add(1, Ordering::Relaxed);
        }
    }
}

/// Snapshot `[start, end)` sequence range for the newest `max_items` flight
/// events and the cumulative non-blocking drop counter.
#[cfg_attr(not(feature = "ble"), allow(dead_code))] // read by ble::treddy
pub fn flight_range(max_items: usize) -> (u64, u64, u32) {
    seed_once();
    let f = FLIGHT.lock().unwrap_or_else(|e| e.into_inner());
    let (lo, hi) = f.tail_range(max_items);
    (lo, hi, FLIGHT_DROPPED.load(Ordering::Relaxed))
}

/// Render one binary flight-ring entry at absolute sequence `seq` into `out`.
#[cfg_attr(not(feature = "ble"), allow(dead_code))] // read by ble::treddy
pub fn flight_item(seq: u64, out: &mut [u8; 48]) -> Option<usize> {
    let f = FLIGHT.lock().unwrap_or_else(|e| e.into_inner());
    f.render_at(seq, out)
}

fn record(line: &str) {
    seed_once();
    match RING.try_lock() {
        Ok(mut r) => r.push_line(line),
        Err(std::sync::TryLockError::Poisoned(e)) => e.into_inner().push_line(line),
        Err(std::sync::TryLockError::WouldBlock) => {
            DROPPED.fetch_add(1, Ordering::Relaxed);
        }
    }
}

/// Begin reading the last `lines` lines of the ring, and how many lines were
/// dropped on a busy lock since boot. Seeds the ring if nothing was ever
/// logged.
#[cfg_attr(not(feature = "ble"), allow(dead_code))] // read by ble::treddy
pub fn read_begin(lines: usize) -> (LogCursor, u32) {
    seed_once();
    let r = RING.lock().unwrap_or_else(|e| e.into_inner());
    (r.cursor_for_tail(lines), DROPPED.load(Ordering::Relaxed))
}

/// Render the next piece of a read begun with [`read_begin`] into `out`
/// (JSON-string-array body, see `logring`). The lock is held for one chunk
/// only, so a slow client cannot stall a logger.
#[cfg_attr(not(feature = "ble"), allow(dead_code))] // read by ble::treddy
pub fn read_chunk(c: &mut LogCursor, out: &mut [u8]) -> usize {
    let r = RING.lock().unwrap_or_else(|e| e.into_inner());
    r.render_json(c, out)
}

/// TAG for every line — matches all six C++ producer sites.
pub const TAG: &core::ffi::CStr = c"esp32tap";

pub const LEVEL_ERROR: u32 = esp_idf_sys::esp_log_level_t_ESP_LOG_ERROR;
pub const LEVEL_WARN: u32 = esp_idf_sys::esp_log_level_t_ESP_LOG_WARN;
pub const LEVEL_INFO: u32 = esp_idf_sys::esp_log_level_t_ESP_LOG_INFO;

/// Lines that are useful on UART0 (e.g., QEMU liveness checks) but would flood
/// the 2.5 KB log ring buffer every few minutes and evict real events.
fn skip_ring(line: &str) -> bool {
    line.starts_with("heartbeat uptime=") || line == "ble: scanning for a heart-rate strap"
}

/// Write one already-rendered line at `level`.
pub fn write_line(level: u32, line: &str) {
    let mut buf = FixedStr::<192>::new();
    buf.push_str(line);
    if skip_ring(buf.as_str()) {
        seed_once();
    } else {
        record(buf.as_str());
    }
    // NUL-terminate in place: `esp_log_write` takes a C string.
    let mut bytes = [0u8; 193];
    let n = core::cmp::min(buf.as_bytes().len(), 192);
    bytes[..n].copy_from_slice(&buf.as_bytes()[..n]);
    bytes[n] = 0;
    // SAFETY: `bytes` is NUL-terminated within its own length, lives on this
    // stack frame for the whole call, and is passed through a "%s\n" format so
    // esp_log_write treats it strictly as data (no format-string injection
    // from log content). TAG is a 'static CStr.
    unsafe {
        esp_idf_sys::esp_log_write(
            level,
            TAG.as_ptr(),
            c"%s\n".as_ptr(),
            bytes.as_ptr() as *const core::ffi::c_char,
        );
    }
}

/// Render `format_args!` into a stack buffer and emit it. No allocation.
pub fn log_fmt(level: u32, args: core::fmt::Arguments<'_>) {
    use core::fmt::Write as _;
    let mut buf = FixedStr::<192>::new();
    let _ = buf.write_fmt(args);
    write_line(level, buf.as_str());
}

#[macro_export]
macro_rules! logi {
    ($($arg:tt)*) => {
        $crate::log::log_fmt($crate::log::LEVEL_INFO, format_args!($($arg)*))
    };
}

#[macro_export]
macro_rules! logw {
    ($($arg:tt)*) => {
        $crate::log::log_fmt($crate::log::LEVEL_WARN, format_args!($($arg)*))
    };
}

#[macro_export]
macro_rules! loge {
    ($($arg:tt)*) => {
        $crate::log::log_fmt($crate::log::LEVEL_ERROR, format_args!($($arg)*))
    };
}

