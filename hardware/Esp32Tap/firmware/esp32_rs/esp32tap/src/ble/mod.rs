/*!
 * The BLE tier — NimBLE on the device.
 *
 * Two roles, one radio:
 *
 *  * **FTMS peripheral** ([`ftms`]) — the treadmill as a Fitness Machine, so
 *    Zwift/QZ/Garmin/an Apple Watch see it. Control Point writes reach the belt
 *    only through `control`, by one of three routes chosen in
 *    `ftms::apply_for`: a Stop through `interval_executor::stop_program_and_belt`;
 *    during a running program, a speed-zero write also through
 *    `stop_program_and_belt` and a nonzero-speed or incline override through
 *    `control::command_program_motion`; and any other write through
 *    `control::command_ftms`. Acks and rejected writes return without
 *    commanding motion, and during a program the write can be refused (a
 *    Treddy-owned program rejects nonzero-speed and incline overrides unless
 *    the app enabled them, and other checks apply; see `ftms::apply_for`). Stop skips the ownership checks but reports
 *    FAILED if motion remains commanded.
 *  * **HRM central** ([`central`]) — scans for a heart-rate strap, subscribes
 *    to its measurement notifications, and publishes the reading into
 *    [`crate::hr`], which the Treddy service (`ble/treddy.rs`) reports to the app.
 *
 * The wire bytes are NOT here. They are in `ble_core` — pure, host-tested,
 * `forbid(unsafe_code)`, and a byte-for-byte port of the working Pi daemons.
 * This module is transport and nothing else: it moves those bytes across a
 * radio and hands a Control Point write to `control.rs`.
 *
 * # The radio is OPTIONAL, and that is the property this tier is designed for
 *
 * QEMU HAS NO BLE RADIO. `nimble_port_init` initialises a controller that does
 * not exist there, so on the emulator this tier does not come up — which is
 * exactly the condition every QEMU gate in the tree now runs under, and
 * exactly what `tools/qemu_scenarios/test_ble_degraded_safety.py` asserts is
 * harmless. A treadmill whose Bluetooth failed must still boot and still
 * move the belt from the physical console. So:
 *
 *  * Bring-up happens on its OWN task, spawned LAST, at priority 3 (below
 *    every WDT-supervised task; only the OTA worker, 2, is lower), after the
 *    belt is already controllable. Nothing waits on
 *    it. A hang here cannot delay the belt reaching a safe state.
 *  * That task is DELIBERATELY EXEMPT FROM THE TASK WATCHDOG, and that is a safety
 *    decision rather than an omission. The task watchdog's action is
 *    `panic -> silent reboot`, and a reboot DROPS THE RELAY MID-RUN. Trading a
 *    working treadmill for a stalled radio is the wrong trade every time:
 *    Bluetooth is a convenience, the belt is the point. `tools/check_wdt_chain.py`
 *    discovers supervised tasks by their `wdt::subscribe_current_task()` call,
 *    so a task that does not subscribe needs no row in the matrix — but the
 *    matrix in `tasks/mod.rs` names this one anyway, with this reason, so the
 *    absence is a documented choice and not a hole somebody forgot to fill.
 *  * Every failure is REPORTED, never silently swallowed: [`status`] is
 *    readable, and the log line names the `esp_err_t`.
 *
 * # Memory
 *
 * NimBLE is not small. What is MEASURED is the STATIC link cost, and only
 * that: the same image built with and without `--features ble` differs by
 * +250,544 B of app image and -28,672 B of free internal RAM at `heap_init`.
 * Those are the README's numbers and they came off a built image.
 *
 * THE RUNTIME HEAP COST IS NOT MEASURED and no figure for it is quoted
 * anywhere in this tree. [`bring_up`] samples the free heap either side of
 * `nimble_port_init` and logs the delta as `ble: heap cost N bytes`, but the
 * controller aborts before that call returns under QEMU — there is no radio —
 * so the instrument has never produced a reading. Whether the stack FITS
 * is therefore an OPEN QUESTION (TLS is gone, which only helps) and the first
 * thing to check on real hardware; bead precor-9_3x-l0h item 2.
 *
 * This header used to claim the runtime cost was measured "rather than
 * estimated" and that "the number in the README came off a running image",
 * sixty lines above the code saying the opposite. It is the paragraph a reader
 * meets first, and a header that overstates a measurement is how the next
 * reader stops checking.
 *
 * Everything this tier allocates AFTER init is bounded by Kconfig
 * (`CONFIG_BT_NIMBLE_MAX_CONNECTIONS`, the msys block counts) or is a `static`
 * here; nothing grows with connection count or with time.
 */

pub mod central;
pub mod ftms;
pub mod ota_ble;
pub mod strap;
pub mod treddy;

use crate::{logi, logw};
use core::sync::atomic::{AtomicBool, AtomicI32, AtomicUsize, Ordering};
use esp_idf_sys as sys;

/// Advertised BLE GAP device name ("Treddy").
///
/// Uses our own product brand rather than a third-party trademark, and saves
/// 5 bytes in the 31-byte Primary ADV packet alongside FTMS service `0x1826`.
pub const DEVICE_NAME: &core::ffi::CStr = c"Treddy";

/// Sentinel for "bring-up has not run yet". `esp_err_t` is `i32` and IDF never
/// uses `i32::MIN` as an error code.
const NOT_STARTED: i32 = i32::MIN;

/// The radio's own report on itself. `ESP_OK` means the host is running; any
/// other value is the `esp_err_t` that stopped it.
static STATUS: AtomicI32 = AtomicI32::new(NOT_STARTED);

/// Heap consumed by the NimBLE stack at init, in bytes. 0 until measured.
static HEAP_COST: AtomicI32 = AtomicI32::new(0);

/// Bytes of heap the BLE stack cost at init, as measured on this boot.
pub fn heap_cost_bytes() -> i32 {
    HEAP_COST.load(Ordering::Relaxed)
}

/// Free internal heap, right now.
fn free_heap() -> u32 {
    // SAFETY: an argument-free IDF accessor that returns an integer by value
    // and touches no Rust memory.
    unsafe { sys::esp_get_free_heap_size() }
}

/// Internal heap that must still be FREE once the radio is advertising.
///
/// The figure was sized for the retired network tier: the app's two TLS
/// sessions (REST and `/ws`) and one more handshake on top, plus the radio's own
/// re-advertise and GATT traffic (2 x 3 + 12 + 6 of slack for fragmentation =
/// 24 KB). TLS has been removed from the firmware, so this is now a
/// conservative floor for the radio alone.
///
/// ESTIMATED from that configuration, NOT MEASURED: the lowest figure
/// [`report_heap`] logs on board 1 under the app and `ship_check --nobelt` is
/// the number that should replace it. The point of logging it as a warning is
/// that the failure this exists for (b210129: the controller refused the
/// advertisement with HCI 0x07, Memory Capacity Exceeded) was otherwise one
/// line nobody read.
pub const HEAP_FLOOR_BYTES: u32 = 24 * 1024;

/// One line: the heap as the radio leaves it. Called after every advertising
/// attempt (boot, and every reconnect), so it is bounded by connection events.
/// EXACT PREFIX `heap: ` — board checks grep it.
pub(crate) fn report_heap(after: &str) {
    // SAFETY: argument-free IDF accessors, and one that takes integer
    // capability flags; all return integers by value and touch no Rust memory.
    let (free, lowest, largest) = unsafe {
        (
            sys::esp_get_free_heap_size(),
            sys::esp_get_minimum_free_heap_size(),
            sys::heap_caps_get_largest_free_block(sys::MALLOC_CAP_INTERNAL | sys::MALLOC_CAP_8BIT),
        )
    };
    if free < HEAP_FLOOR_BYTES {
        logw!(
            "heap: BELOW FLOOR after {}: free {} B < {} B (largest block {} B, lowest {} B)",
            after,
            free,
            HEAP_FLOOR_BYTES,
            largest,
            lowest
        );
    } else {
        logi!(
            "heap: after {}: free {} B, largest block {} B, lowest {} B (floor {} B)",
            after,
            free,
            largest,
            lowest,
            HEAP_FLOOR_BYTES
        );
    }
}

// ---------------------------------------------------------------------------
// Bring-up
// ---------------------------------------------------------------------------

/// Initialise the controller, the HCI transport and the NimBLE host.
///
/// `nimble_port_init` is ONE call that does all three (IDF >= 5.0 folded
/// `esp_bt_controller_init`/`_enable` and `esp_nimble_hci_init` into it), and
/// it returns an `esp_err_t` rather than aborting — which is what makes the
/// no-radio case a reportable failure instead of a crash.
/// Refuse bring-up unless this chip has a Bluetooth identity address burned
/// into its eFuses.
///
/// # This is a CRASH GUARD, not a nicety, and it was written from a measurement
///
/// `nimble_port_init` does NOT return an error when the controller cannot come
/// up. MEASURED under esp-QEMU 9.2.2 (esp32s3), the very next lines after
/// `BLE_INIT: Using main XTAL as clock source` were:
///
/// ```text
///   assert failed: 0x4206ea5c <cached disabled>:1753
///   Backtrace: ...
///   Rebooting...
/// ```
///
/// — an `assert()` inside the closed-source BT controller, which is a panic,
/// which under this firmware's PLAN-normative `CONFIG_ESP_SYSTEM_PANIC_SILENT_REBOOT`
/// is an immediate reset. The device then reboot-looped forever. **A reboot
/// drops the relay mid-run.** So "the radio failing is survivable" cannot be
/// implemented as `match nimble_port_init()`: by the time that call returns
/// there is nothing left to handle. It has to be a guard in FRONT of it.
///
/// # Why the identity address is the right thing to check
///
/// It is not a QEMU sniff, and deliberately so — a check that asks "am I an
/// emulator?" is a check that lies on any hardware it has not met. This asks a
/// question that is *about the radio* and is meaningful on a real board: a BLE
/// device MUST have an identity address, `ble_hs_util_ensure_addr` is called
/// on every sync to obtain one, and `esp_read_mac(ESP_MAC_BT)` reads it out of
/// the same factory eFuse block the controller itself uses. A part whose block
/// is blank cannot advertise a valid address, so bringing the stack up on one
/// is pointless even where it does not abort.
///
/// What "valid" means here, and why each half is checked:
///
///  * **The OUI is not `00:00:00`.** The first three bytes of a factory MAC are
///    an IEEE-assigned Organizationally Unique Identifier; Espressif's are
///    `24:0A:C4`, `30:AE:A4`, `7C:DF:A1` and friends. An all-zero OUI is not an
///    Espressif part with an unusual address, it is an UNPROGRAMMED eFuse block
///    read back as zeros. MEASURED: esp-QEMU returns `00:00:00:00:00:02` —
///    a blank base MAC with the +2 the BT derivation adds — which is precisely
///    why a bare `mac == [0; 6]` test was not enough and is why this checks the
///    OUI instead.
///  * **The multicast bit (bit 0 of byte 0) is clear.** A BLE identity address
///    must be unicast. A part that somehow read back a multicast MAC would
///    advertise an address no central will accept.
///
/// The MAC and the verdict are logged either way, so the decision this made is
/// visible in a boot log rather than inferred.
fn identity_address() -> Result<[u8; 6], sys::esp_err_t> {
    let mut mac = [0u8; 6];
    // SAFETY: `mac` is a live exclusive 6-byte buffer, which is the length
    // ESP_MAC_BT writes; the call takes an integer discriminant and touches
    // nothing else.
    let err = unsafe { sys::esp_read_mac(mac.as_mut_ptr(), sys::esp_mac_type_t_ESP_MAC_BT) };
    if err != sys::ESP_OK {
        return Err(err);
    }
    let oui_blank = mac[0] == 0 && mac[1] == 0 && mac[2] == 0;
    let multicast = mac[0] & 0x01 != 0;
    if oui_blank || multicast {
        logw!(
            "ble: eFuse identity address is not a factory unicast MAC ({:02X}:{:02X}:{:02X}:{:02X}:{:02X}:{:02X})",
            mac[0], mac[1], mac[2], mac[3], mac[4], mac[5]
        );
        return Err(sys::ESP_ERR_INVALID_MAC);
    }
    Ok(mac)
}

fn bring_up() -> Result<(), sys::esp_err_t> {
    // BEFORE ANYTHING ELSE — see `identity_address`. Past this point the
    // controller gets to decide whether this device reboots.
    let mac = identity_address()?;
    logi!(
        "ble: identity address {:02X}:{:02X}:{:02X}:{:02X}:{:02X}:{:02X}",
        mac[0],
        mac[1],
        mac[2],
        mac[3],
        mac[4],
        mac[5]
    );

    let before = free_heap();

    // SAFETY: no arguments. Initialises the BLE controller, the HCI transport
    // and the NimBLE host, and returns `esp_err_t`. On failure it leaves
    // nothing running, so there is no cleanup to do on the error path.
    let err = unsafe { sys::nimble_port_init() };
    if err != sys::ESP_OK {
        return Err(err);
    }

    let after = free_heap();
    let cost = before.saturating_sub(after);
    HEAP_COST.store(cost as i32, Ordering::Relaxed);
    // THE INSTRUMENT FOR THE ONE NUMBER NOBODY HAS. NimBLE's runtime heap cost
    // is UNMEASURED and no figure is quoted for
    // it anywhere in this tree — the controller aborts before this call returns
    // under QEMU, so it cannot be measured here. Nothing greps this line yet,
    // and that is the honest state: it exists so the figure comes off the first
    // real board rather than out of an estimate. Bead precor-9_3x-l0h item 2.
    logi!(
        "ble: heap cost {} bytes (free {} -> {})",
        cost,
        before,
        after
    );

    // Host configuration. `ble_hs_cfg` is a NimBLE global; the callbacks below
    // run on NimBLE's own host task once `nimble_port_freertos_init` starts it.
    //
    // SAFETY: `ble_hs_cfg` is a C global of POD fields. It is written HERE,
    // once, on the bring-up task, BEFORE the host task exists — so there is no
    // concurrent reader and no aliasing. `addr_of_mut!` avoids forming a
    // reference to a `static mut`.
    unsafe {
        let cfg = core::ptr::addr_of_mut!(sys::ble_hs_cfg);
        (*cfg).sync_cb = Some(on_sync);
        (*cfg).reset_cb = Some(on_reset);
        (*cfg).gatts_register_cb = None;
        (*cfg).store_status_cb = Some(sys::ble_store_util_status_rr);
    }

    // The two standard services every peripheral carries: GAP (device name,
    // appearance) and GATT (service-changed). Both are IDF-provided and take
    // no arguments.
    //
    // SAFETY: argument-free NimBLE service constructors, called once, before
    // the host task runs.
    unsafe {
        sys::ble_svc_gap_init();
        sys::ble_svc_gatt_init();
    }

    // SAFETY: `DEVICE_NAME` is a `'static` NUL-terminated literal. NimBLE
    // copies the bytes it needs into its own GAP characteristic storage.
    let name_err = unsafe { sys::ble_svc_gap_device_name_set(DEVICE_NAME.as_ptr()) };
    if name_err != 0 {
        // Not fatal — an unnamed peripheral still works — but say so.
        logw!("ble: device name rejected ({})", name_err);
    }

    ftms::register()?;
    treddy::register()?;

    // NimBLE spawns and owns the host task from here. `nimble_port_run` never
    // returns until `nimble_port_stop`, which this firmware never calls.
    //
    // SAFETY: takes a `'static` function pointer; NimBLE creates the task and
    // owns its lifetime.
    unsafe { sys::nimble_port_freertos_init(Some(host_task)) };
    Ok(())
}

/// NimBLE's host task body. Runs the event loop forever.
///
/// SAFETY: called by NimBLE on the task it just created; the argument is the
/// unused `void *param` of a FreeRTOS task and is never dereferenced.
unsafe extern "C" fn host_task(_param: *mut core::ffi::c_void) {
    sys::nimble_port_run();
    sys::nimble_port_freertos_deinit();
}

/// Set by [`on_sync`], cleared by [`on_reset`]: whether the NimBLE host is
/// synchronised with the controller, i.e. whether any `ble_*` call is legal.
///
/// The tick loop in [`run`] waits on it. Without it the first tick could call
/// `central::start_scan` before sync, and `ble_hs_id_infer_auto` read the
/// still-empty identity table: a LoadProhibited panic at address 0xb on Rev E
/// board 1, when Wi-Fi and TLS (since removed) starting alongside slowed the sync past the
/// first one-second tick.
static SYNCED: AtomicBool = AtomicBool::new(false);

/// Whether the NimBLE host is currently synchronised with the controller.
pub(crate) fn is_synced() -> bool {
    SYNCED.load(Ordering::Acquire)
}

static HOST_CALLOUT: AtomicUsize = AtomicUsize::new(0);

/// 1 s `ble_npl_callout` callback running on `ble_hs` (prio 21): stamps the
/// lock-free `supervisor::note_ble_host_alive()` atomic and re-arms itself.
///
/// SAFETY: invoked by NimBLE on `ble_hs`; `ev` is unused and `HOST_CALLOUT`
/// points to a leaked `'static` `ble_npl_callout`.
unsafe extern "C" fn host_heartbeat_cb(_ev: *mut sys::ble_npl_event) {
    crate::tasks::supervisor::note_ble_host_alive();
    let ptr = HOST_CALLOUT.load(Ordering::Acquire) as *mut sys::ble_npl_callout;
    if !ptr.is_null() {
        let _ = sys::npl_freertos_callout_reset(ptr, 1000);
    }
}

/// Install and arm the 1 s `ble_hs` liveness callout (idempotent across resync).
///
/// SAFETY: called on `ble_hs` inside `on_sync()`; the leaked callout lives for
/// the process lifetime and `nimble_port_get_dflt_eventq()` is live.
unsafe fn arm_host_heartbeat() {
    let mut ptr = HOST_CALLOUT.load(Ordering::Acquire) as *mut sys::ble_npl_callout;
    if ptr.is_null() {
        let co: &'static mut sys::ble_npl_callout = Box::leak(Box::new(core::mem::zeroed()));
        ptr = co as *mut sys::ble_npl_callout;
        sys::npl_freertos_callout_init(
            ptr,
            sys::nimble_port_get_dflt_eventq(),
            Some(host_heartbeat_cb),
            core::ptr::null_mut(),
        );
        HOST_CALLOUT.store(ptr as usize, Ordering::Release);
    }
    crate::tasks::supervisor::note_ble_host_alive();
    let _ = sys::npl_freertos_callout_reset(ptr, 1000);
}

/// The controller and host have synchronised — the radio is usable.
///
/// SAFETY: invoked by NimBLE on its host task with no arguments.
unsafe extern "C" fn on_sync() {
    // Make sure we have an identity address before advertising. `0` = prefer
    // the public address, fall back to a static random one.
    let err = sys::ble_hs_util_ensure_addr(0);
    if err != 0 {
        crate::logw!("ble: no usable identity address ({})", err);
        return;
    }
    SYNCED.store(true, Ordering::Release);
    arm_host_heartbeat();
    if ftms::start_advertising() {
        // Async-safe boot confirmation: dispatched off `ble_hs` to `ota_worker`.
        ota_ble::request_confirm_boot();
    }
    central::on_sync();
}

/// The controller reset. NimBLE re-syncs on its own; log the reason.
///
/// A reset drops every connection, so the FTMS peer is treated as gone even if
/// no DISCONNECT event follows: otherwise a stale connection handle would keep
/// renewing a BLE-commanded lease after re-sync. Idempotent, so a DISCONNECT
/// that does follow costs nothing.
///
/// SAFETY: invoked by NimBLE on its host task; `reason` is a plain int.
unsafe extern "C" fn on_reset(reason: core::ffi::c_int) {
    SYNCED.store(false, Ordering::Release);
    ftms::peer_disconnected();
    crate::logw!("ble: controller reset ({})", reason);
}

// ---------------------------------------------------------------------------
// The task
// ---------------------------------------------------------------------------

/// Stack for the bring-up/housekeeping task.
///
/// `nimble_port_init` runs on this stack and mbedtls-free NimBLE init is
/// modest, but the 1 Hz body below renders a 13-byte notification and walks
/// the connection table, and level-1 interrupts run on the interrupted task's
/// stack. 4096 is the same order as the emulate cycle's 6144 with none of its
/// parse buffers.
pub const STACK_BYTES: usize = 4096;

/// Priority 3: below the session recorder's and the supervisor's 4 and above
/// only the OTA worker's 2, so a radio must never preempt the belt, the serial
/// engine or the supervisor.
pub const PRIORITY: u8 = 3;

/// Housekeeping cadence. The FTMS Treadmill Data characteristic notifies at
/// 1 Hz — the rate the Pi daemon uses and the rate every client expects.
const TICK_MS: u32 = 1000;

/// Bring the radio up, then keep it fed. Never returns.
///
/// NOT WDT-SUPERVISED — see the module header. The whole point of this task is
/// that its failure is survivable, and the task watchdog's remedy (reboot)
/// is not survivable for a run in progress.
pub fn run(_ctx: &'static crate::context::FirmwareContext) -> ! {
    // The strap the user chose last time, before the radio can use it.
    strap::load();
    match bring_up() {
        Ok(()) => {
            STATUS.store(sys::ESP_OK, Ordering::Relaxed);
            logi!("ble: nimble host started");
        }
        Err(e) => {
            STATUS.store(e, Ordering::Relaxed);
            // EXACT STRING — test_ble_degraded_safety.py (via `blec.BLE_UNAVAILABLE`) waits on it, and the whole
            // claim of this tier is that the line below is the ONLY
            // consequence. There is no radio in QEMU, so this is the branch
            // every gate in the tree exercises.
            logw!(
                "ble: unavailable (err {}) — the belt and the console are unaffected",
                e
            );
            // Park. Re-trying an absent controller in a loop would burn CPU
            // the serial engine needs, forever, for a radio that is not going
            // to appear: `nimble_port_init` fails on hardware absence, not on
            // a transient.
            loop {
                crate::tasks::delay_ms(60_000);
            }
        }
    }

    const WAKE_SLICE_MS: u32 = 50;
    const SLICES_PER_TICK: u32 = TICK_MS / WAKE_SLICE_MS;
    let mut slice: u32 = 0;

    loop {
        crate::tasks::delay_ms(WAKE_SLICE_MS);
        slice = slice.wrapping_add(1);
        let synced = SYNCED.load(Ordering::Acquire);
        if synced {
            if treddy::take_push_requested() {
                treddy::push_state_all();
            }
            if treddy::has_pending_bulk() {
                treddy::drain_bulk();
            }
        }
        if slice % SLICES_PER_TICK != 0 {
            continue;
        }
        crate::tasks::supervisor::stamp(crate::tasks::supervisor::Tier::Ble);
        if !synced {
            continue;
        }
        ftms::tick();
        treddy::push_state_all();
        central::tick();
    }
}
