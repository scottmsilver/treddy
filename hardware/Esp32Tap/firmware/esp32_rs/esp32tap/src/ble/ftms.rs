/*!
 * The FTMS peripheral — the treadmill as a Fitness Machine (service 0x1826).
 *
 * TRANSPORT ONLY. Every byte on the wire is produced or consumed by
 * `ble_core::ftms`, which is the host-tested, byte-for-byte port of the
 * working Pi daemon. This file registers the GATT table, advertises, and moves
 * those bytes; it contains no encoding and no opinion about safety.
 *
 * # The Control Point reaches the belt through `control.rs` and nowhere else
 *
 * A peer's write is parsed by `ble_core::ftms::parse_control_point` (total
 * over every byte string), turned into a `CpEffect` carrying `SpeedTenths` /
 * `InclineHalfPct`, and handed to [`crate::control::command_ftms`] — the SAME
 * path `POST /api/speed` and the interval executor take, plus a note that BLE
 * commanded last (which decides the lease's liveness). One lease, one set of
 * clamps, one auto-emulate policy, one `apply_outputs()`.
 *
 * There is deliberately NO clamp here. The Pi daemon clamps in
 * `handle_control_command` because on that side each caller reaches
 * `treadmill_io` through its own socket write and there is no shared choke
 * point. Here there is, so a peer that asks for 40 mph is REFUSED and told
 * `RESULT_INVALID_PARAM` — where the Pi silently substituted 12 mph and moved
 * the belt at a speed nobody asked for.
 *
 * # A BLE peer is untrusted
 *
 * Anything within radio range can write the Control Point; there is no
 * pairing requirement on it (the FTMS spec does not mandate one, and neither
 * shipping client does). The defence is that the write is BOUNDED and
 * VALIDATED before it goes near the belt:
 *
 *  * the ATT value is copied into a fixed [`CP_MAX`]-byte stack buffer and a
 *    longer write is truncated to it — never allocated to fit,
 *  * `parse_control_point` rejects unknown opcodes and short parameters and
 *    cannot panic on any input,
 *  * the resulting motion is the safety controller's to accept or refuse.
 *
 * # Memory
 *
 * The GATT table is built ONCE at bring-up and leaked (NimBLE keeps pointers
 * into it for the life of the process, which is the life of the device, so a
 * `static` and a one-time leak are the same object with different syntax).
 * Nothing else here allocates: the notify path encodes into `[u8; 13]` on the
 * stack, and only ONE peripheral connection is tracked, so the resident cost
 * does not move with connection count.
 */

use crate::control;
use crate::{logi, logw};
use ble_core::backoff::{AdvFailure, AdvRetry};
use ble_core::beacon::{self, MFG_DATA_LEN};
use ble_core::ftms as proto;
use core::sync::atomic::{AtomicBool, AtomicU16, AtomicU32, AtomicUsize, Ordering};
use esp_idf_sys as sys;
use safety_core::safety::controller::SafeMode;

/// Longest Control Point write we will look at. The longest one FTMS defines
/// that this device supports is 3 bytes (opcode + u16 parameter); 20 is one
/// legacy ATT payload and leaves room for a peer that pads.
const CP_MAX: usize = 20;

/// Maximum concurrent peripheral connections (e.g. Treddy Tablet + Zwift/Watch).
const MAX_PERIPHERALS: usize = 2;

#[derive(Clone, Copy)]
struct PeerSlot {
    handle: u16,
    subscribed: u32,
    conn_secs: u32,
}

/// Fixed 2-slot peripheral connection table. Advertising remains active while
/// at least one slot is free (`slots_full() == false`).
static PEERS: std::sync::Mutex<[Option<PeerSlot>; MAX_PERIPHERALS]> =
    std::sync::Mutex::new([None; MAX_PERIPHERALS]);

/// Characteristic value handles, filled by NimBLE during registration.
static H_TREADMILL_DATA: AtomicU16 = AtomicU16::new(0);
// The Control Point's own handle is deliberately NOT kept: the indication is
// answered on the `attr_handle` NimBLE passes to the access callback for the
// write being answered, which is that handle by definition. A cached second
// copy would be state that can disagree with the request in hand.
static H_MACHINE_STATUS: AtomicU16 = AtomicU16::new(0);
static H_TRAINING_STATUS: AtomicU16 = AtomicU16::new(0);

const SUB_TREADMILL_DATA: u32 = 1 << 0;
const SUB_MACHINE_STATUS: u32 = 1 << 1;
const SUB_TRAINING_STATUS: u32 = 1 << 2;
const SUB_TREDDY_STATE: u32 = 1 << 3;
const SUB_TREDDY_BULK: u32 = 1 << 4;
const SUB_TREDDY_OTA: u32 = 1 << 5;

fn is_tracked(handle: u16) -> bool {
    let p = crate::context::lock(&PEERS);
    p.iter().any(|s| s.is_some_and(|slot| slot.handle == handle))
}

fn slots_full() -> bool {
    let p = crate::context::lock(&PEERS);
    p.iter().all(|s| s.is_some())
}

fn peer_subscribed(handle: u16, bit: u32) -> bool {
    let p = crate::context::lock(&PEERS);
    p.iter()
        .any(|s| s.is_some_and(|slot| slot.handle == handle && (slot.subscribed & bit) != 0))
}

pub(crate) fn treddy_state_subscribers() -> [Option<u16>; MAX_PERIPHERALS] {
    let p = crate::context::lock(&PEERS);
    let mut out = [None; MAX_PERIPHERALS];
    for (i, slot) in p.iter().enumerate() {
        if let Some(s) = slot {
            if (s.subscribed & SUB_TREDDY_STATE) != 0 {
                out[i] = Some(s.handle);
            }
        }
    }
    out
}

// ---------------------------------------------------------------------------
// UUIDs
// ---------------------------------------------------------------------------

/// A 16-bit SIG UUID in NimBLE's tagged form.
fn uuid16(value: u16) -> sys::ble_uuid16_t {
    // SAFETY: `ble_uuid16_t` is a bindgen POD of two integers; all-zero is a
    // valid initial value and both fields are then set explicitly. Only the
    // struct's own bytes are touched.
    let mut u: sys::ble_uuid16_t = unsafe { core::mem::zeroed() };
    u.u.type_ = sys::BLE_UUID_TYPE_16 as u8;
    u.value = value;
    u
}

/// NimBLE wants `*const ble_uuid_t`; a `ble_uuid16_t` starts with one.
fn as_uuid(u: &'static sys::ble_uuid16_t) -> *const sys::ble_uuid_t {
    core::ptr::addr_of!(u.u)
}

// ---------------------------------------------------------------------------
// GATT registration
// ---------------------------------------------------------------------------

/// Build and register the FTMS service.
///
/// THE TABLE IS LEAKED ON PURPOSE. `ble_gatts_add_svcs` stores the pointers
/// and dereferences them for the life of the host — NimBLE's own examples use
/// `static const` tables for exactly this reason. A one-time `Box::leak` at
/// bring-up is the same object with the same lifetime, and it is the only way
/// to build a bindgen struct whose field set varies with the IDF version
/// without hand-writing a literal that a version bump would silently break.
/// It happens ONCE, so resident memory is constant.
pub fn register() -> Result<(), sys::esp_err_t> {
    let uuids: &'static mut [sys::ble_uuid16_t; 7] = Box::leak(Box::new([
        uuid16(proto::SERVICE_FTMS),
        uuid16(proto::CHAR_FEATURE),
        uuid16(proto::CHAR_TREADMILL_DATA),
        uuid16(proto::CHAR_SPEED_RANGE),
        uuid16(proto::CHAR_INCLINE_RANGE),
        uuid16(proto::CHAR_CONTROL_POINT),
        uuid16(proto::CHAR_MACHINE_STATUS),
    ]));
    let ts_uuid: &'static mut sys::ble_uuid16_t =
        Box::leak(Box::new(uuid16(proto::CHAR_TRAINING_STATUS)));

    // Value-handle out-params. NimBLE writes through these during
    // registration and never again; they are leaked so the pointers stay
    // valid for the call and beyond it. Slot 1 (the Control Point) is written
    // by NimBLE and never read back — see the note on H_MACHINE_STATUS.
    let handles: &'static mut [u16; 4] = Box::leak(Box::new([0u16; 4]));

    let mut chrs: Vec<sys::ble_gatt_chr_def> = Vec::with_capacity(8);
    let mut chr = |uuid: *const sys::ble_uuid_t, flags: u32, val_handle: *mut u16| {
        // SAFETY: `ble_gatt_chr_def` is a bindgen POD of pointers and
        // integers; zero is its documented "absent" value for every field
        // (NimBLE terminates the array on a NULL uuid), and the fields this
        // build cares about are set explicitly below. Zeroing rather than
        // naming every field is what keeps this correct across IDF versions
        // that add fields.
        let mut c: sys::ble_gatt_chr_def = unsafe { core::mem::zeroed() };
        c.uuid = uuid;
        c.access_cb = Some(access_cb);
        c.flags = flags;
        c.val_handle = val_handle;
        chrs.push(c);
    };

    let f_read = sys::BLE_GATT_CHR_F_READ;
    let f_notify = sys::BLE_GATT_CHR_F_NOTIFY;
    let f_indicate = sys::BLE_GATT_CHR_F_INDICATE;
    let f_write = sys::BLE_GATT_CHR_F_WRITE;

    chr(as_uuid(&uuids[1]), f_read, core::ptr::null_mut());
    chr(
        as_uuid(&uuids[2]),
        f_read | f_notify,
        core::ptr::addr_of_mut!(handles[0]),
    );
    chr(as_uuid(&uuids[3]), f_read, core::ptr::null_mut());
    chr(as_uuid(&uuids[4]), f_read, core::ptr::null_mut());
    // Control Point: write + indicate is what the spec requires. NOTIFY is
    // advertised as well, and that is the daemon's choice carried across —
    // "FTMS spec requires indicate, but many apps (Kinomap, etc.) only
    // subscribe to notifications. We advertise both so either works."
    chr(
        as_uuid(&uuids[5]),
        f_write | f_indicate | f_notify,
        core::ptr::addr_of_mut!(handles[1]),
    );
    chr(
        as_uuid(&uuids[6]),
        f_read | f_notify,
        core::ptr::addr_of_mut!(handles[2]),
    );
    chr(
        as_uuid(ts_uuid),
        f_read | f_notify,
        core::ptr::addr_of_mut!(handles[3]),
    );
    // Terminator: an all-zero entry, which is a NULL uuid.
    // SAFETY: as above — a zeroed POD, which is NimBLE's array terminator.
    chrs.push(unsafe { core::mem::zeroed() });

    let chrs: &'static mut [sys::ble_gatt_chr_def] = Vec::leak(chrs);

    // SAFETY: zeroed POD; every field NimBLE reads is set below, and the
    // trailing entry is the all-zero terminator the API documents.
    let mut svc: sys::ble_gatt_svc_def = unsafe { core::mem::zeroed() };
    svc.type_ = sys::BLE_GATT_SVC_TYPE_PRIMARY as u8;
    svc.uuid = as_uuid(&uuids[0]);
    svc.characteristics = chrs.as_mut_ptr();
    // SAFETY: as above.
    let svcs: &'static mut [sys::ble_gatt_svc_def; 2] =
        Box::leak(Box::new([svc, unsafe { core::mem::zeroed() }]));

    // SAFETY: `svcs` is a `'static` NULL-terminated table whose pointers all
    // reference leaked, never-freed storage. `count_cfg` only measures it;
    // `add_svcs` records it. Both are called once, on the bring-up task,
    // before the host task exists.
    let rc = unsafe {
        let rc = sys::ble_gatts_count_cfg(svcs.as_ptr());
        if rc != 0 {
            rc
        } else {
            sys::ble_gatts_add_svcs(svcs.as_ptr())
        }
    };
    if rc != 0 {
        logw!("ble: FTMS service registration failed ({})", rc);
        return Err(sys::ESP_FAIL);
    }

    // The handles are filled during `ble_gatts_start`, which NimBLE calls from
    // its host task on sync. Publish the ADDRESSES now and read the values
    // later — see `publish_handles`.
    HANDLE_STORE.store(handles.as_mut_ptr() as usize, Ordering::Relaxed);
    logi!("ble: FTMS service registered");
    Ok(())
}

/// Address of the four-handle array, so it can live in an atomic.
///
/// `AtomicUsize` and not `AtomicI32`: a heap address on this part happens to
/// sit below `0x8000_0000` and would survive the round trip through a signed
/// integer, but "happens to" is not a property to depend on — an address with
/// the top bit set would read back negative and any future comparison against
/// it would be wrong.
///
/// Set once by [`register`], read by [`publish_handles`].
static HANDLE_STORE: AtomicUsize = AtomicUsize::new(0);

/// Copy the value handles NimBLE filled in during `ble_gatts_start`.
///
/// Called from the sync callback, i.e. after the GATT database has been
/// started — before that the array is all zeros and a notify would go to
/// handle 0.
fn publish_handles() {
    let p = HANDLE_STORE.load(Ordering::Relaxed);
    if p == 0 {
        return;
    }
    // SAFETY: `p` is the address of a leaked `[u16; 4]` that is never freed
    // and never moved. NimBLE has finished writing it (this runs after
    // `ble_gatts_start`), and this is the only reader.
    let h = unsafe { *(p as *const [u16; 4]) };
    H_TREADMILL_DATA.store(h[0], Ordering::Relaxed);
    H_MACHINE_STATUS.store(h[2], Ordering::Relaxed);
    H_TRAINING_STATUS.store(h[3], Ordering::Relaxed);
}

// ---------------------------------------------------------------------------
// Characteristic access
// ---------------------------------------------------------------------------

/// NimBLE's read/write callback for every FTMS characteristic.
///
/// SAFETY: invoked by NimBLE on its host task. `ctxt` is live for the call and
/// nothing derived from it is retained; `arg` is unused.
unsafe extern "C" fn access_cb(
    conn_handle: u16,
    attr_handle: u16,
    ctxt: *mut sys::ble_gatt_access_ctxt,
    _arg: *mut core::ffi::c_void,
) -> core::ffi::c_int {
    if ctxt.is_null() {
        return sys::BLE_ATT_ERR_UNLIKELY as core::ffi::c_int;
    }
    let op = (*ctxt).op as u32;
    let uuid = (*ctxt).__bindgen_anon_1.chr;
    if uuid.is_null() {
        return sys::BLE_ATT_ERR_UNLIKELY as core::ffi::c_int;
    }
    let short = uuid16_of((*uuid).uuid);

    if op == sys::BLE_GATT_ACCESS_OP_READ_CHR {
        return match short {
            Some(proto::CHAR_FEATURE) => append(ctxt, &proto::encode_feature()),
            Some(proto::CHAR_SPEED_RANGE) => append(ctxt, &proto::encode_speed_range()),
            Some(proto::CHAR_INCLINE_RANGE) => append(ctxt, &proto::encode_incline_range()),
            Some(proto::CHAR_TREADMILL_DATA) => append(ctxt, &treadmill_data()),
            // Machine Status and Training Status answer with the DAEMON'S
            // values. They used to answer with nothing, justified as "what the
            // daemon's snapshot read does for a machine with nothing to say" —
            // which is not what the daemon does: `ftms_service.rs` has an
            // unconditional read handler for each, returning [0x02,0x01] and
            // [0x00,0x01]. Both characteristics have MANDATORY fixed leading
            // fields (Training Status is Flags + Status, minimum 2 octets), so
            // a zero-length read response is a malformed characteristic value.
            // Training Status is mandatory precisely BECAUSE the Control Point
            // is present, and a client that reads it during discovery to
            // decide whether the machine is controllable got 0 bytes.
            Some(proto::CHAR_MACHINE_STATUS) => {
                append(ctxt, &proto::encode_machine_status_stopped())
            }
            Some(proto::CHAR_TRAINING_STATUS) => {
                append(ctxt, &proto::encode_training_status_idle())
            }
            Some(_) => 0,
            None => sys::BLE_ATT_ERR_UNLIKELY as core::ffi::c_int,
        };
    }

    if op == sys::BLE_GATT_ACCESS_OP_WRITE_CHR && short == Some(proto::CHAR_CONTROL_POINT) {
        let mut buf = [0u8; CP_MAX];
        let mut n: u16 = 0;
        // BOUNDED COPY. `ble_hs_mbuf_to_flat` writes at most `CP_MAX` bytes
        // and reports what it took; a longer write is truncated here rather
        // than sized-to-fit anywhere.
        //
        // SAFETY: `(*ctxt).om` is the live mbuf NimBLE is handing us for this
        // call; `buf` is a live exclusive stack buffer whose length is passed
        // explicitly, and `n` is written by the callee.
        let rc = sys::ble_hs_mbuf_to_flat(
            (*ctxt).om,
            buf.as_mut_ptr() as *mut core::ffi::c_void,
            CP_MAX as u16,
            &mut n,
        );
        if rc != 0 {
            return sys::BLE_ATT_ERR_UNLIKELY as core::ffi::c_int;
        }
        let n = core::cmp::min(n as usize, CP_MAX);
        on_control_point(conn_handle, attr_handle, &buf[..n]);
        return 0;
    }

    sys::BLE_ATT_ERR_UNLIKELY as core::ffi::c_int
}

/// The 16-bit value of a UUID, or `None` if it is not a 16-bit one.
///
/// SAFETY: `u` is a live `ble_uuid_t` owned by the GATT table.
unsafe fn uuid16_of(u: *const sys::ble_uuid_t) -> Option<u16> {
    if u.is_null() || (*u).type_ != sys::BLE_UUID_TYPE_16 as u8 {
        return None;
    }
    Some((*(u as *const sys::ble_uuid16_t)).value)
}

/// Append a read response value to the access context's mbuf.
///
/// SAFETY: `ctxt` is live for the call; `data` is a live borrow that outlives
/// it (a stack array in the caller). NimBLE copies the bytes.
unsafe fn append(ctxt: *mut sys::ble_gatt_access_ctxt, data: &[u8]) -> core::ffi::c_int {
    let rc = sys::os_mbuf_append(
        (*ctxt).om,
        data.as_ptr() as *const core::ffi::c_void,
        data.len() as u16,
    );
    if rc == 0 {
        0
    } else {
        sys::BLE_ATT_ERR_INSUFFICIENT_RES as core::ffi::c_int
    }
}

// ---------------------------------------------------------------------------
// The Control Point — the belt edge
// ---------------------------------------------------------------------------

/// A Control Point write that will not be acted on, and the answer it gets.
pub(crate) struct CpRefusal {
    /// The opcode to echo in the response indication.
    pub echo_opcode: u8,
    pub result: u8,
    pub why: &'static str,
}

/// Parse a Control Point write, or decide how to refuse it.
///
/// SPLIT OUT OF [`on_control_point`] ON PURPOSE, and the split is the seam the
/// QEMU shim uses. Everything from here down — `plan`, `effect_of`,
/// `motion_for`, [`apply`], the lease, the clamps and the FTMS result mapping
/// — contains NO FFI and NO radio. Only `access_cb`'s mbuf copy above it does.
/// So `QT ble_cp <hex>` can drive the ENTIRE belt edge of the BLE tier under
/// the existing QEMU harness on a machine with no Bluetooth at all, which is
/// how the Stop-during-a-program defect and the carried-axis window below
/// stopped being review-only claims.
///
/// A ZERO-LENGTH WRITE IS NOT OPCODE 0x00. `parse_control_point(&[])` returns
/// `None` because there is no first byte, and the old recovery
/// (`bytes.first().copied().unwrap_or(0)`) then answered
/// `[0x80, 0x00, 0x02]` — "RequestControl not supported" — naming an opcode
/// the peer never sent, for the one opcode this device ALWAYS accepts. A
/// client debugging its handshake was told the exact opposite of the truth.
/// An empty write is a malformed request, so it gets INVALID_PARAM, and the
/// echoed opcode stays 0 only because the response frame has nowhere else to
/// put "there wasn't one".
pub(crate) fn plan(bytes: &[u8]) -> Result<proto::ControlCommand, CpRefusal> {
    let Some(&opcode) = bytes.first() else {
        return Err(CpRefusal {
            echo_opcode: 0,
            result: proto::RESULT_INVALID_PARAM,
            why: "zero-length write, no opcode",
        });
    };
    match proto::parse_control_point(bytes) {
        Some(cmd) => Ok(cmd),
        // Unknown opcode, or a parameter shorter than the opcode requires.
        // The daemon answers with the byte it saw and NOT_SUPPORTED; do the
        // same, so a client's error message names the opcode it sent.
        None => Err(CpRefusal {
            echo_opcode: opcode,
            result: proto::RESULT_NOT_SUPPORTED,
            why: "unknown opcode or short parameter",
        }),
    }
}

/// Smallest free stack ever seen on the NimBLE host task, in bytes.
/// `u32::MAX` until the first sample.
static HOST_STACK_LOW: AtomicU32 = AtomicU32::new(u32::MAX);

/// The measured free stack on the NimBLE host task, or `None` before the first
/// Control Point write.
pub fn host_stack_low_water() -> Option<u32> {
    match HOST_STACK_LOW.load(Ordering::Relaxed) {
        u32::MAX => None,
        n => Some(n),
    }
}

/// Replace `CONFIG_BT_NIMBLE_HOST_TASK_STACK_SIZE`'s arithmetic with a
/// measurement, taken where the deepest untrusted call chain has just unwound.
///
/// LOGS ONLY ON A NEW MINIMUM, which is what makes this safe to call on a path
/// a radio peer drives. The watermark is monotonically non-increasing, so the
/// number of lines this can ever emit is bounded by the number of distinct
/// minima — a handful in practice, and it cannot be pumped by repeating a
/// write. See the note on log volume in [`apply`].
#[inline(never)]
pub(crate) fn sample_host_stack() {
    // SAFETY: `uxTaskGetStackHighWaterMark(NULL)` reads the calling task's own
    // TCB and returns a byte count. No pointer is dereferenced by us and
    // nothing is retained.
    let free = unsafe { sys::uxTaskGetStackHighWaterMark(core::ptr::null_mut()) } as u32;
    // LOAD/COMPARE/STORE RATHER THAN `fetch_min`, AND THAT IS NOT A STYLE
    // CHOICE. `AtomicU32::fetch_min` here made the xtensa backend emit
    // `error: Undefined temporary symbol` at assembly time — no source
    // location, no symbol name — and reverting just this expression is what
    // turned the image green again (measured, twice, both directions). It
    // lowers to a compare-exchange loop and something in that expansion
    // confuses the assembler in this toolchain.
    //
    // The plain form is also the correct one on the merits: the NimBLE host
    // task is the ONLY writer, since this runs from its own callbacks, so
    // there is no contention for an RMW to win.
    if free < HOST_STACK_LOW.load(Ordering::Relaxed) {
        HOST_STACK_LOW.store(free, Ordering::Relaxed);
        logi!("ble: host task stack low-water {} bytes", free);
    }
}

/// Handle one Control Point write, end to end: parse, act, answer.
///
/// SAFETY: runs on NimBLE's host task; the only raw operations are the
/// notify/indicate sends, each of which is its own block below.
unsafe fn on_control_point(conn_handle: u16, cp_handle: u16, bytes: &[u8]) {
    // ONLY A TRACKED PERIPHERAL LINK MAY COMMAND. Its connection is what
    // renews a BLE-commanded lease and its disconnect is what stops that belt
    // (`tick`, `peer_disconnected_handle`). A write arriving on any other
    // connection (the HRM central's link to a dual-role strap, say) would be
    // motion with no liveness.
    if !is_tracked(conn_handle) {
        logw!("ble: control point write on an untracked connection {} refused", conn_handle);
        indicate(
            conn_handle,
            cp_handle,
            &proto::encode_control_response(
                bytes.first().copied().unwrap_or(0),
                proto::RESULT_FAILED,
            ),
        );
        return;
    }
    let cmd = match plan(bytes) {
        Ok(cmd) => cmd,
        Err(refusal) => {
            logw!(
                "ble: control point opcode {} rejected ({})",
                refusal.echo_opcode,
                refusal.why
            );
            indicate(
                conn_handle,
                cp_handle,
                &proto::encode_control_response(refusal.echo_opcode, refusal.result),
            );
            return;
        }
    };

    let effect = proto::effect_of(cmd);
    let result = apply_for(conn_handle, effect);
    sample_host_stack();
    let completion = proto::complete_control_point(cmd, result);

    // Preserve the daemon's successful wire order: Fitness Machine Status,
    // Training Status, then the Control Point indication. Unlike the daemon,
    // emit the request echo only after this device's safety controller
    // accepted it; a refusal must not announce motion that never happened.
    if let Some(note) = completion.machine_status {
        notify(
            conn_handle,
            H_MACHINE_STATUS.load(Ordering::Relaxed),
            SUB_MACHINE_STATUS,
            note.as_slice(),
        );
    }
    if let Some(ts) = completion.training_status {
        notify(
            conn_handle,
            H_TRAINING_STATUS.load(Ordering::Relaxed),
            SUB_TRAINING_STATUS,
            &ts,
        );
    }

    indicate(conn_handle, cp_handle, &completion.response);
}

/// Turn a Control Point effect into belt motion, through THE ONE PATH.
///
/// Returns the FTMS result code for the indication. No clamping, no
/// pre-validation: `control::command` decides, and this function reports what
/// it decided.
///
/// # Why the BLE surface is `Surface::Http`, and why that is not a shortcut
///
/// `Surface` selects an owner slot in `Guarded` and a `Transport`/handle pair
/// for the lease. A THIRD surface would be a third lease holder, and
/// `SafetyController::connect` emergency-stops when a new generation
/// supersedes a lease-holding one — so a phone on Bluetooth and the same phone
/// on HTTP would take the belt from each other, relay-cycling the treadmill
/// mid-stride every time the user touched the other control.
///
/// They are the same person commanding the same machine from the same room,
/// and treating them as one owner is the honest model. It also leaves the
/// existing arbitration untouched: a running program still refuses BOTH, and
/// `Reject::NotOwner` still means what it meant.
///
/// ONE LEASE, BUT NOT ONE LIVENESS. The write goes through
/// `control::command_ftms`, which records that BLE commanded last. From then
/// on the BLE link keeps the lease alive ([`tick`]) and losing the link stops
/// the belt ([`peer_disconnected`]); the app's `/ws` renews it again only once
/// the app commands (safety sweep M4).
#[inline(never)]
pub(crate) fn apply_for(conn_handle: u16, effect: proto::CpEffect) -> u8 {
    if let proto::CpEffect::Stop { .. } = effect {
        return stop_the_belt();
    }

    let outcome = {
        // PROGRAM FIRST (lock order program -> guarded, `context.rs`), held
        // through the command, so "no program is running" and the BLE lease
        // command below are one decision against a concurrent Start.
        let crate::context::ProgramGuarded { mut p, mut g, program_now, now } =
            crate::context::lock_program_guarded_at();
        if p.running() {
            #[cfg(feature = "net")]
            return program_motion(effect, &mut p, &mut g, program_now, now);
            #[cfg(not(feature = "net"))]
            return program_motion_ble_only(effect, &mut p, &mut g, program_now, now);
        }
        let now_belt = proto::BeltNow {
            speed: g.controller.speed_tenths(),
            incline: g.controller.incline_half_percent(),
            driver: driver_of(g.controller.mode()),
        };
        let (speed, incline) = match proto::motion_for(effect, now_belt) {
            Ok(Some(motion)) => motion,
            Ok(None) => return proto::RESULT_SUCCESS,
            Err(reject) => {
                if cp_log_due() {
                    logw!("ble: control point refused ({:?})", reject);
                }
                return proto::result_for_reject(reject);
            }
        };
        (
            control::command_ftms(&mut g, conn_handle, speed, incline, now),
            speed,
            incline,
        )
    };
    let (outcome, speed, incline) = outcome;

    let loud = cp_log_due();
    match outcome {
        Ok(()) => {
            if loud {
                logi!(
                    "ble: control point accepted (speed {} tenths, incline {} half-pct)",
                    speed.get(),
                    incline.get()
                );
            }
            proto::RESULT_SUCCESS
        }
        Err(control::Reject::NotOwner) => {
            if loud {
                logw!("ble: control point refused — a program owns the belt");
            }
            proto::result_for_reject(proto::CpReject::NotOwner)
        }
        Err(control::Reject::ExecutorInhibited) => {
            if loud {
                logw!("ble: control point refused — program executor is safety-paused");
            }
            proto::result_for_reject(proto::CpReject::Other)
        }
        Err(control::Reject::Refused) => {
            if loud {
                logw!("ble: control point refused by the safety controller");
            }
            proto::result_for_reject(proto::CpReject::Refused)
        }
        Err(control::Reject::ExitInProgress) => {
            proto::result_for_reject(proto::CpReject::ExitInProgress)
        }
        Err(control::Reject::GenerationExhausted) => {
            proto::result_for_reject(proto::CpReject::Other)
        }
        // The proxy-only build cannot drive the belt; an FTMS client is told
        // the write failed rather than that the belt changed.
        Err(control::Reject::ProxyOnly) => proto::result_for_reject(proto::CpReject::Refused),
    }
}

/// A Control Point motion while a program runs, through
/// `net::program::route_motion_in` ([`MotionOrigin::Ble`]): SetTargetSpeed
/// and SetTargetInclination are the program's override (a manual run is
/// split), under the executor's lease. A Start is not a Resume: only the
/// app's pause toggle or the coach resumes a program, so it is refused and
/// touches no lease. Stop never comes here ([`stop_the_belt`]).
///
/// [`MotionOrigin::Ble`]: crate::net::program::MotionOrigin::Ble
#[cfg(feature = "net")]
fn program_motion(
    effect: proto::CpEffect,
    p: &mut program_core::ProgramState,
    g: &mut crate::context::Guarded,
    program_now: safety_core::units::Micros,
    now: safety_core::units::Micros,
) -> u8 {
    use crate::net::program::{route_motion_in, MotionOrigin, MotionReject};
    let (speed, incline) = match effect {
        // The advertised Speed Range minimum (0.80 km/h) decodes to 0.4 mph,
        // below the 0.5 mph a program interval holds: a positive target
        // under it runs at the program's minimum rather than being refused
        // (codex). Zero stays zero, the Stop.
        proto::CpEffect::SetSpeed(s) => {
            use program_core::model::MIN_SPEED_TENTHS;
            let s = if s.get() > 0 && s.get() < MIN_SPEED_TENTHS {
                safety_core::units::SpeedTenths::new(MIN_SPEED_TENTHS)
            } else {
                s
            };
            (Some(s), None)
        }
        proto::CpEffect::SetIncline(i) => (None, Some(control::ftms_incline(i))),
        proto::CpEffect::AckOnly => return proto::RESULT_SUCCESS,
        proto::CpEffect::Start | proto::CpEffect::Stop { .. } => {
            return proto::result_for_reject(proto::CpReject::NotOwner);
        }
    };
    let loud = cp_log_due();
    match route_motion_in(MotionOrigin::Ble, p, g, speed, incline, None, program_now, now) {
        Ok(()) => {
            if loud {
                logi!("ble: control point applied to the running program");
            }
            proto::RESULT_SUCCESS
        }
        Err(why) => {
            if loud {
                logw!("ble: control point refused by the running program ({:?})", why);
            }
            match why {
                MotionReject::Control(control::Reject::Refused) => {
                    proto::result_for_reject(proto::CpReject::Refused)
                }
                MotionReject::Control(control::Reject::ExitInProgress) => {
                    proto::result_for_reject(proto::CpReject::ExitInProgress)
                }
                MotionReject::Control(control::Reject::NotOwner) => {
                    proto::result_for_reject(proto::CpReject::NotOwner)
                }
                _ => proto::result_for_reject(proto::CpReject::Other),
            }
        }
    }
}

#[cfg(not(feature = "net"))]
fn program_motion_ble_only(
    effect: proto::CpEffect,
    p: &mut program_core::ProgramState,
    g: &mut crate::context::Guarded,
    program_now: safety_core::units::Micros,
    now: safety_core::units::Micros,
) -> u8 {
    use program_core::model::{MAX_INCLINE_HALF, MAX_SPEED_TENTHS, MIN_SPEED_TENTHS};
    use safety_core::units::SpeedTenths;

    if g.executor_inhibited && g.executor_inhibited_at.is_some() {
        return proto::result_for_reject(proto::CpReject::Other);
    }
    let (speed, incline) = match effect {
        proto::CpEffect::SetSpeed(s) => {
            let s = if s.get() > 0 && s.get() < MIN_SPEED_TENTHS {
                SpeedTenths::new(MIN_SPEED_TENTHS)
            } else {
                s
            };
            (Some(s), None)
        }
        proto::CpEffect::SetIncline(i) => (None, Some(control::ftms_incline(i))),
        proto::CpEffect::AckOnly => return proto::RESULT_SUCCESS,
        proto::CpEffect::Start | proto::CpEffect::Stop { .. } => {
            return proto::result_for_reject(proto::CpReject::NotOwner);
        }
    };
    if speed == Some(SpeedTenths::ZERO) {
        let plan = p.stop();
        return if crate::tasks::interval_executor::stop_program_and_belt(g, plan, now) {
            proto::RESULT_SUCCESS
        } else {
            proto::result_for_reject(proto::CpReject::Other)
        };
    }
    // Owner decision #3: FTMS is read-only during active Treddy-owned programs
    // unless `ftms_override_allowed()` is enabled.
    if control::executor_is_treddy(g) && !crate::session_runtime::ftms_override_allowed() {
        return proto::result_for_reject(proto::CpReject::NotOwner);
    }
    if p.paused() {
        return proto::result_for_reject(proto::CpReject::Other);
    }
    let Some((cur_s, cur_i)) = p.motion_of_current() else {
        return proto::result_for_reject(proto::CpReject::Other);
    };
    let target_s = speed.unwrap_or(cur_s);
    let target_i = incline.unwrap_or(cur_i);
    if !(MIN_SPEED_TENTHS..=MAX_SPEED_TENTHS).contains(&target_s.get())
        || !(0..=MAX_INCLINE_HALF).contains(&target_i.get())
    {
        return proto::result_for_reject(proto::CpReject::Refused);
    }
    match control::command_program_motion(g, target_s, target_i, now, false) {
        Ok(()) => {
            if !p.split_for_manual(program_now, target_s, target_i) {
                let _ = p.set_override(target_s, target_i);
            }
            proto::RESULT_SUCCESS
        }
        Err(control::Reject::Refused) => proto::result_for_reject(proto::CpReject::Refused),
        Err(control::Reject::ExitInProgress) => {
            proto::result_for_reject(proto::CpReject::ExitInProgress)
        }
        Err(control::Reject::NotOwner) => proto::result_for_reject(proto::CpReject::NotOwner),
        Err(_) => proto::result_for_reject(proto::CpReject::Other),
    }
}

/// Should this Control Point write emit its log line?
///
/// AN UNAUTHENTICATED PEER DRIVES THIS PATH. Each write emitted ~100 bytes of
/// BLOCKING UART0 logging on the NimBLE host task; at ATT write rate (one per
/// connection interval, minimum 7.5 ms) that saturates a 115200-baud console
/// from the car park. It cannot reach the belt and it cannot reboot the device
/// — the serial engine, emulate cycle and executor all run at higher priority
/// and this task is deliberately not WDT-supervised — but it starves the radio
/// and it drowns the console when something else needs reading.
///
/// First write is loud, then one in [`CP_LOG_EVERY`]. The counter resets on
/// disconnect, so an ordinary session (a human pressing buttons) is unchanged
/// and only a flood is thinned.
fn cp_log_due() -> bool {
    CP_WRITES.fetch_add(1, Ordering::Relaxed) % CP_LOG_EVERY == 0
}

static CP_WRITES: AtomicU32 = AtomicU32::new(0);
const CP_LOG_EVERY: u32 = 64;

/// `CpEffect::Stop` — the one Control Point opcode whose failure mode is
/// safety-shaped, and the only stop control a BLE-only peer has.
///
/// EXACTLY what `POST /api/program/stop` does, through the same function:
/// `ProgramState::stop` under the program lock, then
/// `interval_executor::stop_program_and_belt` — the program's stop plan
/// (zero and hand back the executor's lease) and then `control::stop_belt`
/// for whichever surface still holds the belt. Lock order `program` then
/// `guarded`, mandatory, see `context.rs`.
///
/// # Why there is no second command any more (safety sweep M1)
///
/// The previous version commanded zero through `control::command` whenever
/// there had been no program to stop. From Proxy that took the lease and
/// ATTEMPTED AUTO-EMULATE, so a Stop pressed on an idle treadmill started a
/// relay transfer, and the lease it took expired 4 s later; on a manual BLE
/// run it zeroed the belt but never released the lease. `stop_belt` never
/// mints, never enters emulate from Proxy, and hands the lease back.
///
/// The answer is what happened: SUCCESS when the device now commands no
/// motion (which includes "nothing was running"), FAILED otherwise.
#[inline(never)]
fn stop_the_belt() -> u8 {
    let stopped = {
        let crate::context::ProgramGuarded { mut p, mut g, now, .. } =
            crate::context::lock_program_guarded_at();
        let plan = p.stop();
        crate::tasks::interval_executor::stop_program_and_belt(&mut g, plan, now)
    };
    if stopped {
        logi!("ble: control point stop — belt stopped");
        proto::RESULT_SUCCESS
    } else {
        logw!("ble: control point stop — the belt is still commanded");
        proto::result_for_reject(proto::CpReject::Other)
    }
}

// ---------------------------------------------------------------------------
// Notifications
// ---------------------------------------------------------------------------

/// Who has the motor, in the terms `ble_core` needs. In Proxy the console
/// drives and the device's commanded values say nothing about the belt; during
/// an exit nothing may be queued behind the Stop already in progress.
fn driver_of(mode: SafeMode) -> proto::Driver {
    match mode {
        SafeMode::Proxy => proto::Driver::Console,
        SafeMode::EntryWaitGap | SafeMode::EntryWaitFeedback | SafeMode::Emulating => {
            proto::Driver::Device
        }
        SafeMode::ExitWaitGap | SafeMode::ExitWaitFeedback => proto::Driver::Exiting,
    }
}

/// The current Treadmill Data value.
pub(crate) fn treadmill_data() -> [u8; proto::TREADMILL_DATA_LEN] {
    treadmill_data_for(0)
}

fn treadmill_data_for(conn_secs: u32) -> [u8; proto::TREADMILL_DATA_LEN] {
    let (commanded, driver) = {
        let g = crate::context::lock(&crate::CTX.guarded);
        (
            (
                g.controller.speed_tenths(),
                g.controller.incline_half_percent(),
            ),
            driver_of(g.controller.mode()),
        )
    };
    let (speed, incline) = proto::display_motion(driver, commanded, crate::bus::observed());
    let (distance_meters, elapsed_secs) = crate::session_runtime::ftms_metrics();

    let snap = proto::TreadmillSnapshot {
        speed,
        incline,
        distance_meters,
        elapsed_secs,
    };
    let alive = conn_secs.min(u16::MAX as u32) as u16;
    proto::encode_treadmill_data_with_alive(&snap, alive)
}

/// Send an unconditional raw GATT notification (used by `treddy` and `ftms`).
pub(crate) fn notify_raw(conn_handle: u16, attr_handle: u16, data: &[u8]) {
    if attr_handle == 0 || data.is_empty() {
        return;
    }
    // SAFETY: `ble_hs_mbuf_from_flat` COPIES the bytes into a new mbuf, which
    // `ble_gatts_notify_custom` then consumes (it frees the mbuf on every
    // path, success or failure — NimBLE's documented ownership transfer). A
    // null return means the msys pool is exhausted, which is a dropped frame
    // and nothing worse.
    unsafe {
        let om = sys::ble_hs_mbuf_from_flat(
            data.as_ptr() as *const core::ffi::c_void,
            data.len() as u16,
        );
        if om.is_null() {
            return;
        }
        sys::ble_gatts_notify_custom(conn_handle, attr_handle, om);
    }
}

/// Send a notification, but ONLY to a peer that asked for this characteristic.
fn notify(conn_handle: u16, attr_handle: u16, sub_bit: u32, data: &[u8]) {
    if attr_handle == 0 || data.is_empty() {
        return;
    }
    if !peer_subscribed(conn_handle, sub_bit) {
        return;
    }
    notify_raw(conn_handle, attr_handle, data);
}

/// Send an indication (the Control Point's acknowledged response).
///
/// DELIBERATELY NOT GATED ON THE CCCD, unlike [`notify`]. This is a SOLICITED
/// answer to a write the peer made a moment ago on the same characteristic —
/// the peer has demonstrated it wants it, which is exactly what the CCCD check
/// exists to establish for the periodic notifications. Suppressing it would
/// leave a client that writes before it subscribes waiting forever for a
/// response instead of being told what happened to its request.
fn indicate(conn_handle: u16, attr_handle: u16, data: &[u8]) {
    if attr_handle == 0 || data.is_empty() {
        return;
    }
    // SAFETY: same ownership transfer as `notify` — the mbuf is a fresh copy
    // and `ble_gatts_indicate_custom` consumes it on every path.
    unsafe {
        let om = sys::ble_hs_mbuf_from_flat(
            data.as_ptr() as *const core::ffi::c_void,
            data.len() as u16,
        );
        if om.is_null() {
            return;
        }
        sys::ble_gatts_indicate_custom(conn_handle, attr_handle, om);
    }
}

/// 1 Hz: keep a BLE-commanded lease alive, and push Treadmill Data to the
/// connected peer.
///
/// The rate is the daemon's and every client expects it. Nothing is sent when
/// no peer is connected, so an unattended treadmill costs no radio time.
///
/// THE LINK IS BLE'S LIVENESS. While a peer is connected and BLE commanded the
/// belt last, this renews the 4 s manual lease (`control::keep_ftms_lease`).
/// A peer that goes silent is dropped by link supervision and the drop stops
/// the belt ([`peer_disconnected`]); a stalled BLE task stops renewing and the
/// lease stops it.
pub fn tick() {
    if ENDPOINT_DIRTY.load(Ordering::Acquire) && adv_synced() && !slots_full() {
        apply_scan_response();
    }
    if !slots_full() && adv_retry_tick() {
        let _ = start_advertising();
    }
    let snapshot: [Option<PeerSlot>; MAX_PERIPHERALS] = {
        let mut p = crate::context::lock(&PEERS);
        for slot in p.iter_mut().flatten() {
            slot.conn_secs = slot.conn_secs.saturating_add(1);
        }
        *p
    };
    let h_td = H_TREADMILL_DATA.load(Ordering::Relaxed);
    for slot in snapshot.into_iter().flatten() {
        {
            let (mut g, now) = crate::context::lock_guarded_at();
            control::keep_ftms_lease(&mut g, slot.handle, now);
        }
        if (slot.subscribed & SUB_TREADMILL_DATA) != 0 {
            let data = treadmill_data_for(slot.conn_secs);
            notify_raw(slot.handle, h_td, &data);
        }
    }
}

// ---------------------------------------------------------------------------
// Passive BLE endpoint discovery beacon (Scan Response Manufacturer Data)
// ---------------------------------------------------------------------------

/// Current LAN endpoint advertised in the BLE Scan Response (`0xFF` mfg data).
///
/// `ENDPOINT_IP` holds `u32::from_be_bytes(ipv4)` or `0` when unjoined/cleared
/// (so the scan response omits Manufacturer Specific Data and apps never see a
/// bogus `0.0.0.0` URL). `ENDPOINT_PORT_FLAGS` holds
/// `(port as u32) | ((https as u32) << 16)`. `ENDPOINT_SEQ` increments on every
/// mutation and `APPLY_IN_FLIGHT` serializes `ble_gap_adv_rsp_set_fields` across
/// `tick()` and NimBLE GAP callbacks so a slower caller can never overwrite a
/// newer lease (14 B static RAM, 0 heap, 0 unsafe).
static ENDPOINT_IP: AtomicU32 = AtomicU32::new(0);
static ENDPOINT_PORT_FLAGS: AtomicU32 = AtomicU32::new(0);
static ENDPOINT_SEQ: AtomicU32 = AtomicU32::new(0);
static ENDPOINT_DIRTY: AtomicBool = AtomicBool::new(false);
static APPLY_IN_FLIGHT: AtomicBool = AtomicBool::new(false);

/// Encode the currently stored endpoint into the 14-byte `"TRDY"` Manufacturer
/// Specific Data payload, or `None` when no valid unicast IPv4 is bound.
pub fn current_endpoint_mfg_data() -> Option<[u8; MFG_DATA_LEN]> {
    let ip = ENDPOINT_IP.load(Ordering::Acquire);
    if ip == 0 {
        return None;
    }
    let pf = ENDPOINT_PORT_FLAGS.load(Ordering::Acquire);
    let port = (pf & 0xFFFF) as u16;
    let https = ((pf >> 16) & 1) != 0;
    beacon::encode_endpoint_mfg_data(ip.to_be_bytes(), port, https)
}

/// Update the LAN endpoint advertised in the BLE Scan Response.
///
/// Invalid/unjoined inputs (`0.0.0.0`, broadcast, multicast, or port 0) clear
/// the scan response so clients never observe a bogus URL. Safe to call from
/// `main` or the IDF system event loop (lock-free, zero heap, no FFI on the
/// caller's stack); [`start_advertising`] and [`tick`] push the payload to
/// NimBLE via `ble_gap_adv_rsp_set_fields`.
pub fn set_endpoint(ipv4: [u8; 4], port: u16, https: bool) {
    if beacon::encode_endpoint_mfg_data(ipv4, port, https).is_none() {
        clear_endpoint();
        return;
    }
    let pf = (port as u32) | (u32::from(https) << 16);
    ENDPOINT_PORT_FLAGS.store(pf, Ordering::Release);
    ENDPOINT_IP.store(u32::from_be_bytes(ipv4), Ordering::Release);
    ENDPOINT_SEQ.fetch_add(1, Ordering::AcqRel);
    ENDPOINT_DIRTY.store(true, Ordering::Release);
}

/// Clear the LAN endpoint from the BLE Scan Response (e.g. on `LOST_IP`).
pub fn clear_endpoint() {
    ENDPOINT_IP.store(0, Ordering::Release);
    ENDPOINT_SEQ.fetch_add(1, Ordering::AcqRel);
    ENDPOINT_DIRTY.store(true, Ordering::Release);
}

#[cfg(feature = "qemu-test")]
pub(crate) fn is_endpoint_dirty() -> bool {
    ENDPOINT_DIRTY.load(Ordering::Acquire)
}

#[cfg(not(feature = "net"))]
static TREDDY_SVC_UUID: sys::ble_uuid128_t = sys::ble_uuid128_t {
    u: sys::ble_uuid_t {
        type_: sys::BLE_UUID_TYPE_128 as u8,
    },
    value: ble_core::treddy::SERVICE_UUID_LE,
};

/// The scan response. BLE-only builds carry the complete 128-bit Treddy
/// Service UUID (a `'static`), so a scanner finds the app's service with no IP
/// endpoint; net builds carry the optional 14-byte `"TRDY"` Manufacturer
/// Specific Data payload, whose pointer borrows `mfg`. `Default` is bindgen's
/// all-zero value, "field absent" for every field.
fn scan_rsp_fields(mfg: Option<&[u8; MFG_DATA_LEN]>) -> sys::ble_hs_adv_fields {
    let mut rsp = sys::ble_hs_adv_fields::default();
    #[cfg(not(feature = "net"))]
    {
        let _ = mfg;
        rsp.uuids128 = core::ptr::addr_of!(TREDDY_SVC_UUID);
        rsp.num_uuids128 = 1;
        rsp.set_uuids128_is_complete(1);
    }
    #[cfg(feature = "net")]
    if let Some(m) = mfg {
        rsp.mfg_data = m.as_ptr();
        rsp.mfg_data_len = m.len() as u8;
    }
    rsp
}

/// The advertisement: general-discoverable flags, the complete device name and
/// the FTMS 16-bit Service UUID. `DEVICE_NAME` and `SVC_UUID` are `'static`, so
/// the pointers outlive any call that reads them.
fn adv_fields() -> sys::ble_hs_adv_fields {
    let name = super::DEVICE_NAME.to_bytes();
    let mut fields = sys::ble_hs_adv_fields::default();
    fields.flags = (sys::BLE_HS_ADV_F_DISC_GEN | sys::BLE_HS_ADV_F_BREDR_UNSUP) as u8;
    fields.name = name.as_ptr();
    fields.name_len = name.len() as u8;
    fields.set_name_is_complete(1);
    fields.uuids16 = core::ptr::addr_of!(SVC_UUID);
    fields.num_uuids16 = 1;
    fields.set_uuids16_is_complete(1);
    fields
}

/// TEST IMAGE ONLY (`QT ble_adv_payload`): the advertisement and the scan
/// response exactly as [`start_advertising`] hands them to NimBLE, encoded by
/// NimBLE's own `ble_hs_adv_set_fields` (the encoder `ble_gap_adv_set_fields`
/// and `ble_gap_adv_rsp_set_fields` run) against the 31-byte legacy limit.
/// QEMU has no radio, so this is how a scenario reads what a scanner would.
/// Each entry is `(rc, bytes, len)`: advertisement first, then scan response.
#[cfg(feature = "qemu-test")]
pub(crate) fn test_adv_payloads() -> [(core::ffi::c_int, [u8; 31], u8); 2] {
    let mfg = current_endpoint_mfg_data();
    let encode = |f: &sys::ble_hs_adv_fields| {
        let mut buf = [0u8; 31];
        let mut len = 0u8;
        // SAFETY: `f` holds only `'static` pointers or pointers into `mfg`,
        // which outlives this call; `buf` is 31 writable bytes and `max_len`
        // says so; `len` is a valid out-parameter. The encoder is pure: it
        // writes AD structures into `buf` and touches no host state.
        let rc = unsafe { sys::ble_hs_adv_set_fields(f, buf.as_mut_ptr(), &mut len, 31) };
        (rc, buf, len)
    };
    [encode(&adv_fields()), encode(&scan_rsp_fields(mfg.as_ref()))]
}

fn set_scan_response_raw(mfg: Option<&[u8; MFG_DATA_LEN]>) -> core::ffi::c_int {
    #[cfg(feature = "qemu-test")]
    if test_adv_sim_active() {
        return 0;
    }
    let rsp = scan_rsp_fields(mfg);
    // SAFETY: `rsp` holds only `'static` pointers or pointers into `mfg`,
    // which outlives this call. NimBLE copies the bytes into the controller
    // before returning.
    unsafe { sys::ble_gap_adv_rsp_set_fields(&rsp) }
}

fn apply_scan_response() -> bool {
    if APPLY_IN_FLIGHT
        .compare_exchange(false, true, Ordering::AcqRel, Ordering::Acquire)
        .is_err()
    {
        ENDPOINT_DIRTY.store(true, Ordering::Release);
        return false;
    }
    // Snapshot generation BEFORE clearing dirty and reading payload so any
    // concurrent update during the HCI call is detected and re-applied on the
    // next 1 Hz tick, and APPLY_IN_FLIGHT prevents stale overwrites.
    let seq = ENDPOINT_SEQ.load(Ordering::Acquire);
    ENDPOINT_DIRTY.swap(false, Ordering::AcqRel);
    let mfg = current_endpoint_mfg_data();
    let rc = set_scan_response_raw(mfg.as_ref());
    let changed = ENDPOINT_SEQ.load(Ordering::Acquire) != seq;
    if rc != 0 || changed {
        ENDPOINT_DIRTY.store(true, Ordering::Release);
    }
    APPLY_IN_FLIGHT.store(false, Ordering::Release);
    if rc != 0 {
        logw!("ble: scan response update failed ({}); retrying", rc);
    }
    rc == 0 && !changed
}

// ---------------------------------------------------------------------------
// GAP
// ---------------------------------------------------------------------------

/// Packed [`AdvRetry`] state (bd precor-9_3x-qwzb): 0 = idle (advertising or
/// connected), nonzero = retrying with bounded backoff on the 1 Hz BLE tick.
/// One native 32-bit word: 4 B static RAM, 0 heap, lock-free across NimBLE's
/// host task and the BLE housekeeping task.
static ADV_RETRY: AtomicU32 = AtomicU32::new(0);

fn update_adv_retry<R>(mut f: impl FnMut(&mut AdvRetry) -> R) -> R {
    let mut cur = ADV_RETRY.load(Ordering::Acquire);
    loop {
        let mut state = AdvRetry::from_bits(cur);
        let res = f(&mut state);
        let next = state.to_bits();
        if next == cur {
            return res;
        }
        match ADV_RETRY.compare_exchange(cur, next, Ordering::AcqRel, Ordering::Acquire) {
            Ok(_) => return res,
            Err(observed) => cur = observed,
        }
    }
}

fn adv_retry_clear() {
    ADV_RETRY.store(0, Ordering::Release);
}

/// Clear `ADV_RETRY` only if it still holds the snapshot `before` read before
/// `start_advertising_once()`. Returns the prior failure count when cleared
/// (or `0` when `before == 0`). If the NimBLE host task already replaced
/// `ADV_RETRY` during the call (e.g. connect -> disconnect -> failed re-adv),
/// its newer retry state is left untouched (codex P1, bd qwzb).
fn adv_retry_clear_if(before: u32) -> u32 {
    if before == 0 {
        return 0;
    }
    match ADV_RETRY.compare_exchange(before, 0, Ordering::AcqRel, Ordering::Acquire) {
        Ok(_) => AdvRetry::from_bits(before).failures(),
        Err(_) => 0,
    }
}

fn adv_retry_tick() -> bool {
    update_adv_retry(|r| r.tick())
}

fn adv_retry_failure() -> AdvFailure {
    update_adv_retry(|r| r.on_failure())
}

enum AdvOutcome {
    Started,
    AlreadyActive,
    Failed(&'static str, core::ffi::c_int),
}

#[cfg(feature = "qemu-test")]
struct AdvSim {
    active: bool,
    fail_remaining: u32,
    fail_rc: core::ffi::c_int,
    attempts: u32,
    ok: u32,
}

#[cfg(feature = "qemu-test")]
static ADV_SIM: std::sync::Mutex<AdvSim> = std::sync::Mutex::new(AdvSim {
    active: false,
    fail_remaining: 0,
    fail_rc: 0,
    attempts: 0,
    ok: 0,
});

/// TEST IMAGE ONLY (`QT ble_adv_sim <fail_count> <rc> [keep]`): simulate
/// `fail_count` failed advertising starts (returning `rc`, e.g. 519 = HCI 0x07
/// or 2 = BLE_HS_EALREADY) followed by success, without touching the absent
/// QEMU radio (bd precor-9_3x-qwzb). When `keep_retry` is true, existing
/// `ADV_RETRY` state and attempt counters are preserved so a test can inject
/// `BLE_HS_EALREADY` while `pending == 1`.
#[cfg(feature = "qemu-test")]
pub(crate) fn test_adv_sim(fail_count: u32, fail_rc: core::ffi::c_int, keep_retry: bool) {
    let mut g = crate::context::lock(&ADV_SIM);
    g.active = true;
    g.fail_remaining = fail_count;
    g.fail_rc = fail_rc;
    if !keep_retry {
        g.attempts = 0;
        g.ok = 0;
        adv_retry_clear();
    }
}

/// TEST IMAGE ONLY (`QT ble_adv_state`): `(attempts, ok, pending, failures)`.
#[cfg(feature = "qemu-test")]
pub(crate) fn test_adv_state() -> (u32, u32, bool, u32) {
    let g = crate::context::lock(&ADV_SIM);
    let r = AdvRetry::from_bits(ADV_RETRY.load(Ordering::Acquire));
    (g.attempts, g.ok, r.is_pending(), r.failures())
}

#[cfg(feature = "qemu-test")]
fn test_adv_sim_active() -> bool {
    crate::context::lock(&ADV_SIM).active
}

/// Perform one NimBLE advertising start attempt, routing both production FFI
/// and `qemu-test` simulation through the same `BLE_HS_EALREADY` outcome
/// mapping.
fn start_advertising_raw() -> Result<(), (&'static str, core::ffi::c_int)> {
    #[cfg(feature = "qemu-test")]
    {
        let mut g = crate::context::lock(&ADV_SIM);
        if g.active {
            g.attempts += 1;
            if g.fail_remaining > 0 {
                g.fail_remaining -= 1;
                return Err(("advertising failed to start", g.fail_rc));
            }
            g.ok += 1;
            return Ok(());
        }
    }

    let fields = adv_fields();
    // SAFETY: `ble_gap_adv_params` is a bindgen POD with bitfields; zero is
    // the documented "field absent" value, and every field this advertisement
    // uses is set explicitly. `fields` holds only `'static` pointers
    // ([`adv_fields`]), so they outlive the call that reads them (NimBLE
    // copies the payload into the controller). `ble_gap_adv_active` takes no
    // arguments.
    unsafe {
        if sys::ble_gap_adv_active() != 0 {
            Err(("already advertising", sys::BLE_HS_EALREADY as core::ffi::c_int))
        } else {
            let rc = sys::ble_gap_adv_set_fields(&fields);
            if rc != 0 {
                Err(("advertisement payload rejected", rc))
            } else {
                let mut own_addr_type: u8 = 0;
                let rc = sys::ble_hs_id_infer_auto(0, &mut own_addr_type);
                if rc != 0 {
                    Err(("no identity address", rc))
                } else {
                    let mut params: sys::ble_gap_adv_params = core::mem::zeroed();
                    params.conn_mode = sys::BLE_GAP_CONN_MODE_UND as u8;
                    params.disc_mode = sys::BLE_GAP_DISC_MODE_GEN as u8;
                    // `BLE_HS_FOREVER` is `INT32_MAX` (nimble/host/ble_hs.h).
                    let rc = sys::ble_gap_adv_start(
                        own_addr_type,
                        core::ptr::null(),
                        i32::MAX,
                        &params,
                        Some(gap_event),
                        core::ptr::null_mut(),
                    );
                    if rc == 0 {
                        Ok(())
                    } else {
                        Err(("advertising failed to start", rc))
                    }
                }
            }
        }
    }
}

fn start_advertising_once() -> AdvOutcome {
    match start_advertising_raw() {
        Ok(()) => AdvOutcome::Started,
        Err((_, rc)) if rc == sys::BLE_HS_EALREADY as core::ffi::c_int => AdvOutcome::AlreadyActive,
        Err((what, rc)) => AdvOutcome::Failed(what, rc),
    }
}

fn adv_synced() -> bool {
    #[cfg(feature = "qemu-test")]
    if test_adv_sim_active() {
        return true;
    }
    super::is_synced()
}

/// Advertising payload and start. Returns `true` when advertising is now
/// active (`AdvOutcome::Started` or `AlreadyActive`). Keeps advertising until
/// both peripheral slots are occupied (`slots_full()`).
pub fn start_advertising() -> bool {
    let before = ADV_RETRY.load(Ordering::Acquire);
    if slots_full() || !adv_synced() {
        let _ = adv_retry_clear_if(before);
        return false;
    }
    publish_handles();
    super::treddy::publish_handles();
    let _ = apply_scan_response();
    match start_advertising_once() {
        AdvOutcome::Started => {
            let prior = adv_retry_clear_if(before);
            if prior > 0 {
                logi!(
                    "ble: advertising FTMS+Treddy as {:?} (recovered after {} failed attempts)",
                    super::DEVICE_NAME,
                    prior
                );
            } else {
                logi!("ble: advertising FTMS+Treddy as {:?}", super::DEVICE_NAME);
            }
            super::report_heap("advertising");
            true
        }
        AdvOutcome::AlreadyActive => {
            let _ = adv_retry_clear_if(before);
            true
        }
        AdvOutcome::Failed(what, rc) => {
            if slots_full() || !adv_synced() {
                let _ = adv_retry_clear_if(before);
                return false;
            }
            let plan = adv_retry_failure();
            if plan.should_log {
                logw!(
                    "ble: {} ({}); retrying in {}s (attempt {})",
                    what,
                    rc,
                    plan.retry_in_secs,
                    plan.failures
                );
                super::report_heap("advertising failed");
            }
            false
        }
    }
}

/// The advertised service UUID. `static` because NimBLE reads it out of
/// `ble_hs_adv_fields` while building the payload.
static SVC_UUID: sys::ble_uuid16_t = sys::ble_uuid16_t {
    u: sys::ble_uuid_t {
        type_: sys::BLE_UUID_TYPE_16 as u8,
    },
    value: proto::SERVICE_FTMS,
};

/// A peer connected (GAP CONNECT with status 0).
///
/// No FFI, so the QEMU shim (`QT ble_link up <handle>`) calls exactly this —
/// the radio-free half of the connect event.
pub(crate) fn peer_connected(handle: u16) {
    {
        let mut peers = crate::context::lock(&PEERS);
        if let Some(existing) = peers
            .iter_mut()
            .find(|s| s.is_some_and(|slot| slot.handle == handle))
        {
            *existing = Some(PeerSlot {
                handle,
                subscribed: 0,
                conn_secs: 0,
            });
        } else if let Some(free) = peers.iter_mut().find(|s| s.is_none()) {
            *free = Some(PeerSlot {
                handle,
                subscribed: 0,
                conn_secs: 0,
            });
        }
    }
    adv_retry_clear();
    logi!("ble: peripheral peer connected (handle {})", handle);
}

/// One peripheral peer disconnected (`BLE_GAP_EVENT_DISCONNECT`).
pub(crate) fn peer_disconnected_handle(handle: u16) {
    {
        let mut peers = crate::context::lock(&PEERS);
        for slot in peers.iter_mut() {
            if slot.is_some_and(|s| s.handle == handle) {
                *slot = None;
            }
        }
    }
    CP_WRITES.store(0, Ordering::Relaxed);
    adv_retry_clear();
    {
        let (mut g, now) = crate::context::lock_guarded_at();
        control::ftms_link_lost(&mut g, handle, now);
    }
    super::treddy::on_disconnect(handle);
}

/// All peripheral peers disconnected (host reset or `QT ble_link down`).
pub(crate) fn peer_disconnected() {
    let handles: [Option<u16>; MAX_PERIPHERALS] = {
        let mut peers = crate::context::lock(&PEERS);
        let mut out = [None; MAX_PERIPHERALS];
        for (i, slot) in peers.iter_mut().enumerate() {
            out[i] = slot.take().map(|s| s.handle);
        }
        out
    };
    CP_WRITES.store(0, Ordering::Relaxed);
    adv_retry_clear();
    for h in handles.into_iter().flatten() {
        {
            let (mut g, now) = crate::context::lock_guarded_at();
            control::ftms_link_lost(&mut g, h, now);
        }
        super::treddy::on_disconnect(h);
    }
}

/// Request 251-byte DLE, 2M PHY, and low-latency connection parameters
/// (`15-30 ms` interval, `latency 0`, `3.0 s` supervision timeout).
///
/// SAFETY: invoked on NimBLE's host task with a live `conn_handle`.
unsafe fn configure_link(conn_handle: u16) {
    let _ = sys::ble_gap_set_data_len(conn_handle, 251, 2120);
    let _ = sys::ble_gap_set_prefered_le_phy(
        conn_handle,
        sys::BLE_GAP_LE_PHY_2M_MASK as u8,
        sys::BLE_GAP_LE_PHY_2M_MASK as u8,
        0,
    );
    let mut params: sys::ble_gap_upd_params = core::mem::zeroed();
    params.itvl_min = 12; // 15 ms (12 * 1.25 ms)
    params.itvl_max = 24; // 30 ms (24 * 1.25 ms)
    params.latency = 0;
    params.supervision_timeout = 300; // 3.0 s (300 * 10 ms)
    params.min_ce_len = 0;
    params.max_ce_len = 0;
    let _ = sys::ble_gap_update_params(conn_handle, &params);
}

/// GAP events for the PERIPHERAL role.
///
/// SAFETY: invoked by NimBLE on its host task; `event` is live for the call.
unsafe extern "C" fn gap_event(
    event: *mut sys::ble_gap_event,
    _arg: *mut core::ffi::c_void,
) -> core::ffi::c_int {
    if event.is_null() {
        return 0;
    }
    match (*event).type_ as u32 {
        sys::BLE_GAP_EVENT_CONNECT => {
            let c = &(*event).__bindgen_anon_1.connect;
            if c.status == 0 {
                peer_connected(c.conn_handle);
                configure_link(c.conn_handle);
                // Keep advertising until both peripheral slots are occupied.
                if !slots_full() {
                    let _ = start_advertising();
                }
            } else {
                // The connection failed; go back to being findable.
                let _ = start_advertising();
            }
        }
        sys::BLE_GAP_EVENT_DISCONNECT => {
            let d = &(*event).__bindgen_anon_1.disconnect;
            let handle = d.conn.conn_handle;
            logi!(
                "ble: peripheral peer {} disconnected (reason {})",
                handle,
                d.reason
            );
            peer_disconnected_handle(handle);
            let _ = start_advertising();
        }
        sys::BLE_GAP_EVENT_CONN_UPDATE => {
            let u = &(*event).__bindgen_anon_1.conn_update;
            logi!(
                "ble: conn {} params updated (status {})",
                u.conn_handle,
                u.status
            );
        }
        sys::BLE_GAP_EVENT_ADV_COMPLETE => {
            let _ = start_advertising();
        }
        sys::BLE_GAP_EVENT_SUBSCRIBE => on_subscribe(&(*event).__bindgen_anon_1.subscribe),
        _ => {}
    }
    0
}

/// A client wrote a CCCD. Record it per-peer, and send the initial value.
///
/// SAFETY: `sub` is a live borrow of the event union member NimBLE is handing
/// us for this call, selected by the event type. Nothing is retained.
#[inline(never)]
unsafe fn on_subscribe(sub: &sys::ble_gap_event__bindgen_ty_1__bindgen_ty_13) {
    let wants = sub.cur_notify() != 0 || sub.cur_indicate() != 0;
    let h = sub.attr_handle;

    let bit = if h == H_TREADMILL_DATA.load(Ordering::Relaxed) {
        SUB_TREADMILL_DATA
    } else if h == H_MACHINE_STATUS.load(Ordering::Relaxed) {
        SUB_MACHINE_STATUS
    } else if h == H_TRAINING_STATUS.load(Ordering::Relaxed) {
        SUB_TRAINING_STATUS
    } else if h == super::treddy::state_notify_handle() && h != 0 {
        SUB_TREDDY_STATE
    } else if h == super::treddy::bulk_stream_handle() && h != 0 {
        SUB_TREDDY_BULK
    } else if h == super::treddy::ota_ctrl_handle() && h != 0 {
        SUB_TREDDY_OTA
    } else {
        return;
    };

    {
        let mut peers = crate::context::lock(&PEERS);
        for slot in peers.iter_mut().flatten() {
            if slot.handle == sub.conn_handle {
                if wants {
                    slot.subscribed |= bit;
                } else {
                    slot.subscribed &= !bit;
                }
            }
        }
    }
    if !wants {
        return;
    }

    match bit {
        SUB_MACHINE_STATUS => notify(
            sub.conn_handle,
            h,
            bit,
            &proto::encode_machine_status_stopped(),
        ),
        SUB_TRAINING_STATUS => {
            notify(sub.conn_handle, h, bit, &proto::encode_training_status_idle())
        }
        SUB_TREDDY_STATE => super::treddy::request_push(),
        _ => {}
    }
}
