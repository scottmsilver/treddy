//! Where the board's internal RAM goes, read off the board (bead rjlb).
//!
//! Board 1 has no PSRAM. Its boot log itemised two numbers (BLE's
//! `nimble_port_init` cost and the free heap after advertising) and left about
//! 54 KB of the drop from heap init unattributed. [`mark`] logs the heap after
//! each init step in `main`, so the next boot itemises the rest.
//!
//! [`idle_tick`] logs it again once the device has settled, because the
//! after-advertising figure is taken while `main` still holds its 16 KB stack
//! (`main_task: Returned from app_main()` comes after it), and that is not the
//! heap two apps and a Stop actually share. It repeats every
//! [`IDLE_EVERY_S`] so the line survives the 2.5 KB log ring. With the BLE
//! tier built it also reports the NimBLE mbuf pools' low-water marks, which is
//! what `CONFIG_BT_NIMBLE_MSYS_*_BLOCK_COUNT` should be sized against.
//!
//! EXACT PREFIX `heap: `, as `ble::report_heap`: board checks grep it. The
//! same three accessors as there, so the numbers compare line to line.

use crate::logi;
use core::sync::atomic::{AtomicU32, Ordering};
use esp_idf_sys as sys;

/// The first idle report, in seconds of uptime: after BLE has advertised and
/// `main` has returned on board 1 (both well inside 10 s).
pub const IDLE_FIRST_S: u32 = 30;

/// Seconds between idle reports (30 minutes so `/api/log` stays quiet).
pub const IDLE_EVERY_S: u32 = 1800;

static NEXT_IDLE_S: AtomicU32 = AtomicU32::new(IDLE_FIRST_S);

/// (free, largest free block, lowest free since boot), in bytes.
fn sample() -> (u32, u32, u32) {
    // SAFETY: argument-free IDF accessors, and one that takes integer
    // capability flags; all return integers by value and touch no Rust memory.
    unsafe {
        (
            sys::esp_get_free_heap_size(),
            sys::heap_caps_get_largest_free_block(sys::MALLOC_CAP_INTERNAL | sys::MALLOC_CAP_8BIT) as u32,
            sys::esp_get_minimum_free_heap_size(),
        )
    }
}

/// One line: the heap as the init step `step` leaves it. Boot path only.
pub fn mark(step: &str) {
    let (free, largest, lowest) = sample();
    logi!("heap: after {}: free {} B, largest block {} B, lowest {} B", step, free, largest, lowest);
}

/// Called once a second (`tasks::supervisor`). Logs at [`IDLE_FIRST_S`] and
/// every [`IDLE_EVERY_S`] after, so at most one line per five minutes.
pub fn idle_tick(uptime_s: u32) {
    if uptime_s < NEXT_IDLE_S.load(Ordering::Relaxed) {
        return;
    }
    NEXT_IDLE_S.store(uptime_s.saturating_add(IDLE_EVERY_S), Ordering::Relaxed);
    let (free, largest, lowest) = sample();
    logi!(
        "heap: idle at {} s: free {} B, largest block {} B, lowest {} B",
        uptime_s,
        free,
        largest,
        lowest
    );
    #[cfg(feature = "ble")]
    report_msys();
}

/// NimBLE's mbuf pools: `msys_1`/`msys_2`, block size, count and the fewest
/// ever free.
///
/// ONLY ONCE THE HOST IS UP (codex review): the walk takes no lock, so it
/// must not race `nimble_port_init` building the list. After that the list is
/// never changed (NimBLE registers every pool at init and frees none), and the
/// counters it copies are single words, which an Xtensa load reads whole. A
/// reading one update stale is fine for a low-water mark. Under QEMU (no
/// radio) the host never comes up and this logs nothing.
#[cfg(feature = "ble")]
fn report_msys() {
    if crate::ble::status() != crate::ble::Status::Up {
        return;
    }
    let mut pool: *mut sys::os_mempool = core::ptr::null_mut();
    for _ in 0..64 {
        // SAFETY: `info` is a live exclusive POD the call fills in; `pool` is
        // null (start of the list) or the handle the previous call returned,
        // which NimBLE never frees. The walk is bounded by the loop count.
        let mut info: sys::os_mempool_info = unsafe { core::mem::zeroed() };
        pool = unsafe { sys::os_mempool_info_get_next(pool, &mut info) };
        if pool.is_null() {
            break;
        }
        let name: &[u8] = &info.omi_name.map(|c| c as u8);
        let len = name.iter().position(|&b| b == 0).unwrap_or(name.len());
        let name = core::str::from_utf8(&name[..len]).unwrap_or("?");
        if name.starts_with("msys") {
            logi!(
                "heap: nimble {}: {} x {} B, fewest free {} of {}",
                name,
                info.omi_num_blocks,
                info.omi_block_size,
                info.omi_min_free,
                info.omi_num_blocks
            );
        }
    }
}
