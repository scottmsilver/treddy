//! Custom `Treddy GATT Service` (`74726564-6479-4001-8000-00805f9b34fb`).
//!
//! Six characteristics (`ble_core::treddy`):
//!   1. `CMD_STOP_PAUSE` (`4002`, Write With Response): safety fast lane.
//!   2. `CMD_CONTROL`    (`4003`, Write With Response): framed binary commands.
//!   3. `STATE_NOTIFY`   (`4004`, Read + Notify): 44 B `StateFrame` at 1 Hz + edges.
//!   4. `BULK_STREAM`    (`4005`, Write + Notify): chunked JSON readback (`LogJson`, `ProgJson`, `HrmJson`, `LastRunJson`).
//!   5. `OTA_CTRL`       (`4006`, Read + Write + Notify + Indicate): authenticated 4 KB-window OTA control.
//!   6. `OTA_DATA`       (`4007`, Write Without Response): 4 KB window packet ingress.
//!
//! All wire parsing/encoding lives in `ble_core::treddy` (`#![forbid(unsafe_code)]`).
//! `dispatch_write` and `dispatch_read` are pure safe functions also driven by
//! `QT ble_gatt_w` / `QT ble_gatt_r` / `QT ble_gatt_disc` in `qemu-test`.

use crate::context::{lock, lock_guarded_at, lock_program_guarded_at, ProgramGuarded};
use crate::control::{self, LeaseKind, Surface};
use crate::hr;
use crate::session_runtime;
use crate::tasks::interval_executor::{
    apply_plan, apply_program_entry_treddy, stop_program_and_belt,
};
use crate::{logi, logw};
use ble_core::treddy::{
    self, BulkReq, ControlCmd, StagedProgram, StateFrame, StopPauseCmd, StopPauseOp,
    ATT_ERR_AUTH_REQUIRED, ATT_ERR_BAD_FORMAT, ATT_ERR_CONSOLE_HAS_BELT,
    ATT_ERR_EXITING, ATT_ERR_FAULT_LATCHED, ATT_ERR_GEN_EXHAUSTED, ATT_ERR_INHIBITED,
    ATT_ERR_NOT_OWNER, ATT_ERR_NO_PAUSED_PROG, ATT_ERR_PROXY_ONLY, ATT_ERR_REFUSED, ATT_OK,
    BULK_CHUNK_HEADER_LEN, BULK_KIND_HRM_JSON, BULK_KIND_LAST_RUN_JSON, BULK_KIND_LOG_JSON,
    BULK_KIND_PROG_JSON, CHAR_BULK_STREAM_UUID_LE, CHAR_CMD_CONTROL_UUID_LE,
    CHAR_CMD_STOP_PAUSE_UUID_LE, CHAR_ID_BULK_STREAM, CHAR_ID_CMD_CONTROL,
    CHAR_ID_CMD_STOP_PAUSE, CHAR_ID_OTA_CTRL, CHAR_ID_OTA_DATA, CHAR_ID_STATE_NOTIFY,
    CHAR_OTA_CTRL_UUID_LE, CHAR_OTA_DATA_UUID_LE, CHAR_STATE_NOTIFY_UUID_LE, HRM_OP_FORGET,
    HRM_OP_SCAN, HRM_OP_SELECT, INTERVAL_OP_ADJUST_DURATION, INTERVAL_OP_EXTEND,
    INTERVAL_OP_PREV, INTERVAL_OP_SKIP, INTERVAL_OP_START_LOADED, MODE_EMULATE, MODE_EXITING,
    MODE_FAULT, MODE_PROXY, PROG_COMMIT_LOAD_AND_START, PROG_COMMIT_LOAD_ONLY,
    PROG_COMMIT_REPLACE_ACTIVE, SERVICE_UUID_LE, STATE_FLAG_AUTH_OK, STATE_FLAG_AUTH_REQUIRED,
    STATE_FLAG_COMPLETED, STATE_FLAG_CONSOLE_FRESH, STATE_FLAG_FAULT, STATE_FLAG_FTMS_OVERRIDE,
    STATE_FLAG_HRM_CONNECTED,
    STATE_FLAG_INHIBITED, STATE_FLAG_LAST_RUN_PENDING, STATE_FLAG_MANUAL, STATE_FLAG_PAUSED,
    STATE_FLAG_RELAY, STATE_FLAG_RUNNING, STATE_FLAG_TREAD_OK, STATE_FRAME_LEN,
};
use core::fmt::Write as _;
use core::sync::atomic::{AtomicBool, AtomicU16, AtomicU8, AtomicUsize, Ordering};
use esp_idf_sys as sys;
use program_core::model::{
    Interval, Program, MAX_INCLINE_HALF, MAX_SPEED_TENTHS, MIN_SPEED_TENTHS,
};
use safety_core::safety::controller::SafeMode;
use safety_core::units::{InclineHalfPct, Micros, SpeedTenths};
use safety_core::FixedStr;
use std::sync::Mutex;

const ATT_MAX_WRITE: usize = 244;
const BULK_CHUNK_PAYLOAD_MAX: usize = 236;
const APP_TOKEN_KEY: &core::ffi::CStr = c"app_token";
const APP_TOKEN_LEN: usize = 32;

/// Characteristic value handles populated by NimBLE during `ble_gatts_start`.
static H_STATE_NOTIFY: AtomicU16 = AtomicU16::new(0);
static H_BULK_STREAM: AtomicU16 = AtomicU16::new(0);
static H_OTA_CTRL: AtomicU16 = AtomicU16::new(0);
static HANDLE_STORE: AtomicUsize = AtomicUsize::new(0);

static STATE_SEQ: AtomicU16 = AtomicU16::new(0);
static LAST_CMD_SEQ_ACK: AtomicU8 = AtomicU8::new(0);
static PUSH_REQUESTED: AtomicBool = AtomicBool::new(false);

/// Static staging buffer for `ProgBegin` / `ProgChunk` / `ProgCommit` (never on
/// the `ble_hs` task stack).
static STAGED: Mutex<StagedProgram> = Mutex::new(StagedProgram::new());

/// Optional `app_token` control authentication state (`K_ctrl`).
struct AuthState {
    loaded: bool,
    k_ctrl: Option<[u8; APP_TOKEN_LEN]>,
    authed_conns: [Option<u16>; 2],
}

static AUTH: Mutex<AuthState> = Mutex::new(AuthState {
    loaded: false,
    k_ctrl: None,
    authed_conns: [None; 2],
});

fn ensure_auth_loaded(a: &mut AuthState) {
    if a.loaded {
        return;
    }
    a.loaded = true;
    let mut h: sys::nvs_handle_t = 0;
    if crate::hal::nvs::open_rw(&mut h) == sys::ESP_OK {
        let mut buf = [0u8; APP_TOKEN_LEN];
        if crate::hal::nvs::read(h, APP_TOKEN_KEY, &mut buf) == Some(APP_TOKEN_LEN) {
            a.k_ctrl = Some(buf);
        }
        crate::hal::nvs::close(h);
    }
}

fn auth_status(conn_handle: u16) -> (bool, bool) {
    let mut a = lock(&AUTH);
    ensure_auth_loaded(&mut a);
    let required = a.k_ctrl.is_some();
    let ok = !required || a.authed_conns.iter().any(|&c| c == Some(conn_handle));
    (required, ok)
}

/// Pending `BULK_STREAM` request (parsed on `ble_hs`, rendered off `ble_hs` by
/// `ble::run` or by `dispatch_read` in QEMU).
static PENDING_BULK: Mutex<Option<(u16, BulkReq)>> = Mutex::new(None);

/// Rendered bulk response buffer for chunked readback (used by QEMU `QT ble_gatt_r`
/// and by `ble::run`'s `drain_bulk()`).
struct BulkResp {
    req_id: u8,
    data: Vec<u8>,
    offset: usize,
    chunk_idx: u16,
    done: bool,
}

static BULK_RESP: Mutex<BulkResp> = Mutex::new(BulkResp {
    req_id: 0,
    data: Vec::new(),
    offset: 0,
    chunk_idx: 0,
    done: true,
});

/// Signal `ble::run` to push an immediate `STATE_NOTIFY` frame on the next wake.
pub fn request_push() {
    PUSH_REQUESTED.store(true, Ordering::Release);
}

pub(crate) fn take_push_requested() -> bool {
    PUSH_REQUESTED.swap(false, Ordering::AcqRel)
}

pub(crate) fn has_pending_bulk() -> bool {
    lock(&PENDING_BULK).is_some()
}

// ---------------------------------------------------------------------------
// GATT Registration
// ---------------------------------------------------------------------------

fn uuid128(le: [u8; 16]) -> sys::ble_uuid128_t {
    // SAFETY: `ble_uuid128_t` is a bindgen POD of a tag and 16-byte array;
    // zeroing and setting both fields leaves no uninitialized bytes.
    let mut u: sys::ble_uuid128_t = unsafe { core::mem::zeroed() };
    u.u.type_ = sys::BLE_UUID_TYPE_128 as u8;
    u.value = le;
    u
}

fn as_uuid(u: &'static sys::ble_uuid128_t) -> *const sys::ble_uuid_t {
    core::ptr::addr_of!(u.u)
}

/// Register the 6-characteristic Treddy GATT Service with NimBLE.
pub fn register() -> Result<(), sys::esp_err_t> {
    let uuids: &'static mut [sys::ble_uuid128_t; 7] = Box::leak(Box::new([
        uuid128(SERVICE_UUID_LE),
        uuid128(CHAR_CMD_STOP_PAUSE_UUID_LE),
        uuid128(CHAR_CMD_CONTROL_UUID_LE),
        uuid128(CHAR_STATE_NOTIFY_UUID_LE),
        uuid128(CHAR_BULK_STREAM_UUID_LE),
        uuid128(CHAR_OTA_CTRL_UUID_LE),
        uuid128(CHAR_OTA_DATA_UUID_LE),
    ]));
    let handles: &'static mut [u16; 3] = Box::leak(Box::new([0u16; 3]));

    let mut chrs: Vec<sys::ble_gatt_chr_def> = Vec::with_capacity(7);
    let mut add_chr = |uuid: *const sys::ble_uuid_t,
                       flags: u32,
                       char_id: u8,
                       val_handle: *mut u16| {
        // SAFETY: `ble_gatt_chr_def` is a bindgen POD where zero is the
        // documented absent value for all optional fields.
        let mut c: sys::ble_gatt_chr_def = unsafe { core::mem::zeroed() };
        c.uuid = uuid;
        c.access_cb = Some(access_cb);
        c.arg = char_id as usize as *mut core::ffi::c_void;
        c.flags = flags;
        c.val_handle = val_handle;
        chrs.push(c);
    };

    let f_read = sys::BLE_GATT_CHR_F_READ;
    let f_write = sys::BLE_GATT_CHR_F_WRITE;
    let f_wnr = sys::BLE_GATT_CHR_F_WRITE_NO_RSP;
    let f_notify = sys::BLE_GATT_CHR_F_NOTIFY;
    let f_indicate = sys::BLE_GATT_CHR_F_INDICATE;

    add_chr(
        as_uuid(&uuids[1]),
        f_write,
        CHAR_ID_CMD_STOP_PAUSE,
        core::ptr::null_mut(),
    );
    add_chr(
        as_uuid(&uuids[2]),
        f_write,
        CHAR_ID_CMD_CONTROL,
        core::ptr::null_mut(),
    );
    add_chr(
        as_uuid(&uuids[3]),
        f_read | f_notify,
        CHAR_ID_STATE_NOTIFY,
        core::ptr::addr_of_mut!(handles[0]),
    );
    add_chr(
        as_uuid(&uuids[4]),
        f_write | f_notify,
        CHAR_ID_BULK_STREAM,
        core::ptr::addr_of_mut!(handles[1]),
    );
    add_chr(
        as_uuid(&uuids[5]),
        f_read | f_write | f_notify | f_indicate,
        CHAR_ID_OTA_CTRL,
        core::ptr::addr_of_mut!(handles[2]),
    );
    add_chr(
        as_uuid(&uuids[6]),
        f_wnr,
        CHAR_ID_OTA_DATA,
        core::ptr::null_mut(),
    );
    // SAFETY: zeroed terminator required by NimBLE.
    chrs.push(unsafe { core::mem::zeroed() });

    let chrs: &'static mut [sys::ble_gatt_chr_def] = Vec::leak(chrs);
    // SAFETY: zeroed POD with required primary service fields populated.
    let mut svc: sys::ble_gatt_svc_def = unsafe { core::mem::zeroed() };
    svc.type_ = sys::BLE_GATT_SVC_TYPE_PRIMARY as u8;
    svc.uuid = as_uuid(&uuids[0]);
    svc.characteristics = chrs.as_mut_ptr();
    // SAFETY: zeroed terminator for `ble_gatts_add_svcs`.
    let svcs: &'static mut [sys::ble_gatt_svc_def; 2] =
        Box::leak(Box::new([svc, unsafe { core::mem::zeroed() }]));

    // SAFETY: `svcs` is a `'static` leaked NULL-terminated table registered once
    // before the NimBLE host task starts.
    let rc = unsafe {
        let rc = sys::ble_gatts_count_cfg(svcs.as_ptr());
        if rc != 0 {
            rc
        } else {
            sys::ble_gatts_add_svcs(svcs.as_ptr())
        }
    };
    if rc != 0 {
        logw!("ble: Treddy GATT service registration failed ({})", rc);
        return Err(sys::ESP_FAIL);
    }
    HANDLE_STORE.store(handles.as_mut_ptr() as usize, Ordering::Relaxed);
    logi!("ble: Treddy GATT service registered");
    Ok(())
}

/// Copy value handles populated by NimBLE during `ble_gatts_start`.
pub(crate) fn publish_handles() {
    let p = HANDLE_STORE.load(Ordering::Relaxed);
    if p == 0 {
        return;
    }
    // SAFETY: `p` is the address of the leaked `[u16; 3]` populated by NimBLE.
    let h = unsafe { *(p as *const [u16; 3]) };
    H_STATE_NOTIFY.store(h[0], Ordering::Relaxed);
    H_BULK_STREAM.store(h[1], Ordering::Relaxed);
    H_OTA_CTRL.store(h[2], Ordering::Relaxed);
}

pub(crate) fn state_notify_handle() -> u16 {
    H_STATE_NOTIFY.load(Ordering::Relaxed)
}

pub(crate) fn bulk_stream_handle() -> u16 {
    H_BULK_STREAM.load(Ordering::Relaxed)
}

pub(crate) fn ota_ctrl_handle() -> u16 {
    H_OTA_CTRL.load(Ordering::Relaxed)
}

/// NimBLE read/write callback for all 6 Treddy GATT characteristics.
///
/// SAFETY: invoked by NimBLE on `ble_hs`; `ctxt` is live for the duration of
/// the call and nothing derived from it is retained.
unsafe extern "C" fn access_cb(
    conn_handle: u16,
    _attr_handle: u16,
    ctxt: *mut sys::ble_gatt_access_ctxt,
    arg: *mut core::ffi::c_void,
) -> core::ffi::c_int {
    if ctxt.is_null() {
        return sys::BLE_ATT_ERR_UNLIKELY as core::ffi::c_int;
    }
    let char_id = arg as usize as u8;
    let op = (*ctxt).op as u32;

    if op == sys::BLE_GATT_ACCESS_OP_READ_CHR {
        let mut buf = [0u8; 64];
        return match dispatch_read(conn_handle, char_id, &mut buf) {
            Ok(n) => {
                let rc = sys::os_mbuf_append(
                    (*ctxt).om,
                    buf.as_ptr() as *const core::ffi::c_void,
                    n as u16,
                );
                if rc == 0 {
                    0
                } else {
                    sys::BLE_ATT_ERR_INSUFFICIENT_RES as core::ffi::c_int
                }
            }
            Err(att) => att as core::ffi::c_int,
        };
    }

    if op == sys::BLE_GATT_ACCESS_OP_WRITE_CHR {
        let mut buf = [0u8; ATT_MAX_WRITE];
        let mut n: u16 = 0;
        let rc = sys::ble_hs_mbuf_to_flat(
            (*ctxt).om,
            buf.as_mut_ptr() as *mut core::ffi::c_void,
            ATT_MAX_WRITE as u16,
            &mut n,
        );
        if rc != 0 {
            return sys::BLE_ATT_ERR_UNLIKELY as core::ffi::c_int;
        }
        let n = core::cmp::min(n as usize, ATT_MAX_WRITE);
        let status = dispatch_write(conn_handle, char_id, &buf[..n]);
        super::ftms::sample_host_stack();
        return status as core::ffi::c_int;
    }

    sys::BLE_ATT_ERR_UNLIKELY as core::ffi::c_int
}

// ---------------------------------------------------------------------------
// Safe Dispatcher (shared by NimBLE `access_cb` and QEMU `QT ble_gatt_*`)
// ---------------------------------------------------------------------------

fn reject_to_att(r: control::Reject) -> u8 {
    match r {
        control::Reject::ExecutorInhibited => ATT_ERR_INHIBITED,
        control::Reject::NotOwner => ATT_ERR_NOT_OWNER,
        control::Reject::Refused => ATT_ERR_REFUSED,
        control::Reject::ExitInProgress => ATT_ERR_EXITING,
        control::Reject::GenerationExhausted => ATT_ERR_GEN_EXHAUSTED,
        control::Reject::ProxyOnly => ATT_ERR_PROXY_ONLY,
    }
}

fn console_has_belt(g: &crate::context::Guarded) -> bool {
    g.executor_inhibited && g.executor_inhibited_at.is_some()
}

/// Handle a peer disconnect: expire any Treddy-owned manual or program lease,
/// clear session auth, and abort any in-flight BLE OTA for `conn_handle`.
pub(crate) fn on_disconnect(conn_handle: u16) {
    {
        let mut a = lock(&AUTH);
        for slot in &mut a.authed_conns {
            if *slot == Some(conn_handle) {
                *slot = None;
            }
        }
    }
    super::ota_ble::on_disconnect(conn_handle);
    let ended = {
        let (mut g, now) = lock_guarded_at();
        control::treddy_link_lost(&mut g, conn_handle, now)
    };
    if ended {
        request_push();
    }
}

/// Pure safe write dispatcher for all 6 Treddy GATT characteristics.
/// Returns ATT status (`0x00` = OK, or `0x80..=0x8B`).
pub(crate) fn dispatch_write(conn_handle: u16, char_id: u8, payload: &[u8]) -> u8 {
    match char_id {
        CHAR_ID_CMD_STOP_PAUSE => handle_stop_pause(conn_handle, payload),
        CHAR_ID_CMD_CONTROL => handle_control(conn_handle, payload),
        CHAR_ID_BULK_STREAM => {
            let Some(req) = BulkReq::parse(payload) else {
                return ATT_ERR_BAD_FORMAT;
            };
            *lock(&PENDING_BULK) = Some((conn_handle, req));
            ATT_OK
        }
        CHAR_ID_OTA_CTRL => super::ota_ble::write_ctrl(conn_handle, payload),
        CHAR_ID_OTA_DATA => super::ota_ble::write_data(conn_handle, payload),
        _ => ATT_ERR_BAD_FORMAT,
    }
}

/// Pure safe read dispatcher for readable Treddy GATT characteristics.
pub(crate) fn dispatch_read(
    conn_handle: u16,
    char_id: u8,
    out: &mut [u8],
) -> Result<usize, u8> {
    match char_id {
        CHAR_ID_STATE_NOTIFY => {
            if out.len() < STATE_FRAME_LEN {
                return Err(ATT_ERR_BAD_FORMAT);
            }
            let frame = build_state_frame(conn_handle);
            let mut tmp = [0u8; STATE_FRAME_LEN];
            frame.encode(&mut tmp);
            out[..STATE_FRAME_LEN].copy_from_slice(&tmp);
            Ok(STATE_FRAME_LEN)
        }
        CHAR_ID_OTA_CTRL => super::ota_ble::read_ctrl(out),
        CHAR_ID_BULK_STREAM => read_bulk_chunk(out),
        _ => Err(ATT_ERR_BAD_FORMAT),
    }
}

fn handle_stop_pause(conn_handle: u16, payload: &[u8]) -> u8 {
    let Some(cmd) = StopPauseCmd::parse(payload) else {
        return ATT_ERR_BAD_FORMAT;
    };
    let status = match cmd.op {
        StopPauseOp::Stop => {
            let ProgramGuarded { mut p, mut g, now, .. } = lock_program_guarded_at();
            let plan = p.stop();
            if stop_program_and_belt(&mut g, plan, now) {
                ATT_OK
            } else {
                ATT_ERR_REFUSED
            }
        }
        StopPauseOp::EmergencyStop => {
            let ProgramGuarded { mut p, mut g, now, .. } = lock_program_guarded_at();
            let _ = p.stop();
            if control::emergency_stop_belt(&mut g, now) {
                ATT_OK
            } else {
                ATT_ERR_REFUSED
            }
        }
        StopPauseOp::Pause => {
            let ProgramGuarded { mut p, mut g, program_now, now } = lock_program_guarded_at();
            if !p.running() {
                // No program: Pause stops the belt exactly as Stop does (Pi
                // parity: `_apply_pause_toggle` always zeroes speed). A peer's
                // FTMS-commanded belt has no program to pause.
                let plan = p.stop();
                if stop_program_and_belt(&mut g, plan, now) {
                    ATT_OK
                } else {
                    ATT_ERR_REFUSED
                }
            } else {
                let plan = p.prepare_pause();
                match apply_plan(&mut g, plan, false, now) {
                    Ok(_) => {
                        control::note_user_pause(&mut g);
                        p.commit_pause(program_now);
                        ATT_OK
                    }
                    Err(reject) => {
                        let executor_owns = control::owner(&g, Surface::Executor)
                            .identity()
                            .is_some_and(|id| g.controller.owner() == Some(id));
                        let motion_already_zero = g.controller.mode() == SafeMode::Proxy
                            || g.controller.speed_tenths().is_zero();
                        if !executor_owns && motion_already_zero {
                            g.executor_inhibited = true;
                            let pause_at = g.executor_inhibited_at.unwrap_or(program_now);
                            if !p.paused() {
                                let _ = p.tick(pause_at);
                            }
                            let _ = p.pause_due_to_safety(pause_at);
                            control::note_user_pause(&mut g);
                            let mode_code = crate::log::safe_mode_code(g.controller.mode());
                            let iv = p.current_interval().min(u8::MAX as usize) as u8;
                            drop(g);
                            crate::log::record_flight(crate::log::FlightEvent::PauseSync {
                                mode: mode_code,
                                iv,
                            });
                            crate::logw!("pgm:psync");
                            ATT_OK
                        } else {
                            reject_to_att(reject)
                        }
                    }
                }
            }
        }
        StopPauseOp::Resume => {
            if !control::may_start_program() {
                return ATT_ERR_PROXY_ONLY;
            }
            let ProgramGuarded { mut p, mut g, program_now, now } = lock_program_guarded_at();
            if !p.running() || !p.paused() {
                return ATT_ERR_NO_PAUSED_PROG;
            }
            let prepared = p.prepare_resume(program_now);
            if prepared.plan().is_empty() {
                return ATT_ERR_REFUSED;
            }
            match apply_program_entry_treddy(
                &mut g,
                conn_handle,
                prepared.plan(),
                now,
                LeaseKind::AppDeadman,
            ) {
                Ok(_) => {
                    g.executor_inhibited = false;
                    g.executor_inhibited_at = None;
                    p.commit_resume(prepared);
                    p.set_lease_kind(LeaseKind::AppDeadman);
                    ATT_OK
                }
                Err(reject) => {
                    g.executor_inhibited = true;
                    reject_to_att(reject)
                }
            }
        }
        StopPauseOp::ProxyHandback => {
            let ProgramGuarded { mut p, mut g, now, .. } = lock_program_guarded_at();
            let _ = p.stop();
            if control::proxy_handback(&mut g, now) {
                ATT_OK
            } else {
                ATT_ERR_REFUSED
            }
        }
        StopPauseOp::ResetFault => {
            let (mut g, now) = lock_guarded_at();
            if control::clear_fault(&mut g, now) {
                ATT_OK
            } else {
                ATT_ERR_FAULT_LATCHED
            }
        }
    };
    if status == ATT_OK {
        LAST_CMD_SEQ_ACK.store(cmd.seq, Ordering::Relaxed);
        request_push();
    }
    status
}

fn handle_control(conn_handle: u16, payload: &[u8]) -> u8 {
    let Some((seq, cmd)) = ControlCmd::parse(payload) else {
        return ATT_ERR_BAD_FORMAT;
    };

    // Enforce optional control auth when `app_token` is provisioned in NVS.
    match cmd {
        ControlCmd::AuthSession { hmac } => {
            let mut a = lock(&AUTH);
            ensure_auth_loaded(&mut a);
            if let Some(k_ctrl) = a.k_ctrl {
                let nonce = super::ota_ble::current_nonce();
                let expected = treddy::ctrl_auth_hmac(&k_ctrl, &nonce);
                if !treddy::ct_eq32(&expected, &hmac) {
                    return ATT_ERR_AUTH_REQUIRED;
                }
                if !a.authed_conns.iter().any(|&c| c == Some(conn_handle)) {
                    for slot in &mut a.authed_conns {
                        if slot.is_none() {
                            *slot = Some(conn_handle);
                            break;
                        }
                    }
                }
            }
            LAST_CMD_SEQ_ACK.store(seq, Ordering::Relaxed);
            request_push();
            return ATT_OK;
        }
        ControlCmd::Heartbeat => {
            let (mut g, now) = lock_guarded_at();
            control::keep_treddy_leases(&mut g, conn_handle, now);
            LAST_CMD_SEQ_ACK.store(seq, Ordering::Relaxed);
            return ATT_OK;
        }
        _ => {
            let (required, ok) = auth_status(conn_handle);
            if required && !ok {
                return ATT_ERR_AUTH_REQUIRED;
            }
        }
    }

    let status = match cmd {
        ControlCmd::Heartbeat | ControlCmd::AuthSession { .. } => ATT_OK,
        ControlCmd::SetSpeed { speed_tenths } => {
            handle_set_motion(conn_handle, Some(SpeedTenths::new(speed_tenths as i32)), None)
        }
        ControlCmd::SetIncline { incline_half } => {
            handle_set_motion(conn_handle, None, Some(InclineHalfPct::new(incline_half as i32)))
        }
        ControlCmd::SetEmulate { enabled } => {
            if enabled {
                if control::PROXY_ONLY {
                    ATT_ERR_PROXY_ONLY
                } else {
                    let (mut g, now) = lock_guarded_at();
                    match control::command_treddy(
                        &mut g,
                        conn_handle,
                        SpeedTenths::ZERO,
                        InclineHalfPct::ZERO,
                        now,
                    ) {
                        Ok(()) => ATT_OK,
                        Err(r) => reject_to_att(r),
                    }
                }
            } else {
                let ProgramGuarded { mut p, mut g, now, .. } = lock_program_guarded_at();
                let _ = p.stop();
                if control::proxy_handback(&mut g, now) {
                    ATT_OK
                } else {
                    ATT_ERR_REFUSED
                }
            }
        }
        ControlCmd::SetUserMetrics {
            weight_lbs,
            vest_lbs,
            ftms_override_allowed,
        } => {
            session_runtime::set_user_metrics(weight_lbs, vest_lbs);
            session_runtime::set_ftms_override_allowed(ftms_override_allowed);
            ATT_OK
        }
        ControlCmd::QuickStart {
            speed_tenths,
            incline_half,
            duration_min,
            weight_lbs,
            vest_lbs,
        } => {
            if !control::may_start_program() {
                return ATT_ERR_PROXY_ONLY;
            }
            let spd = speed_tenths as i32;
            let inc = incline_half as i32;
            if !(MIN_SPEED_TENTHS..=MAX_SPEED_TENTHS).contains(&spd)
                || !(0..=MAX_INCLINE_HALF).contains(&inc)
            {
                return ATT_ERR_REFUSED;
            }
            let ProgramGuarded { mut p, mut g, program_now, now } = lock_program_guarded_at();
            quick_start_in(
                conn_handle,
                &mut p,
                &mut g,
                program_now,
                now,
                QuickStartArgs {
                    speed_tenths: spd,
                    incline_half: inc,
                    duration_min,
                    weight_lbs,
                    vest_lbs,
                },
            )
        }
        ControlCmd::ProgBegin {
            total_intervals,
            manual,
            crc32,
            weight_lbs,
            vest_lbs,
            name,
        } => {
            let mut st = lock(&STAGED);
            if st.begin(total_intervals, manual, crc32, weight_lbs, vest_lbs, name) {
                ATT_OK
            } else {
                ATT_ERR_BAD_FORMAT
            }
        }
        ControlCmd::ProgChunk {
            start_idx,
            count,
            raw_intervals,
        } => {
            let mut st = lock(&STAGED);
            if st.push_chunk(start_idx, count, raw_intervals) {
                ATT_OK
            } else {
                ATT_ERR_BAD_FORMAT
            }
        }
        ControlCmd::ProgCommit { action } => handle_prog_commit(conn_handle, action),
        ControlCmd::IntervalOp { sub_op, delta_s } => {
            handle_interval_op(conn_handle, sub_op, delta_s)
        }
        ControlCmd::HrmOp { sub_op, addr } => handle_hrm_op(sub_op, addr),
        ControlCmd::AckRun { run_seq } => {
            let _ = session_runtime::ack_run(run_seq);
            ATT_OK
        }
    };
    if status == ATT_OK {
        LAST_CMD_SEQ_ACK.store(seq, Ordering::Relaxed);
        request_push();
    }
    status
}

/// Start the loaded program. The caller holds BOTH locks and passes the two
/// readings taken under them ([`ProgramGuarded`]): the program clock starts at
/// `program_now`, the safety entry decides at `now`.
pub(crate) fn start_loaded_treddy(
    conn_handle: u16,
    p: &mut program_core::ProgramState,
    g: &mut crate::context::Guarded,
    program_now: Micros,
    now: Micros,
) -> u8 {
    // A refusal changes nothing: checked before the inhibit can be touched.
    if control::exit_in_progress(g) {
        return ATT_ERR_EXITING;
    }
    let prepared = p.prepare_start(program_now, 0, 0);
    if prepared.plan().is_empty() {
        return ATT_ERR_REFUSED;
    }
    // The tablet takes over an FTMS-held belt (bd precor-9_3x-6qs4).
    match control::treddy_takeover(g, conn_handle, now, |g| {
        apply_program_entry_treddy(g, conn_handle, prepared.plan(), now, LeaseKind::AppDeadman)
    }) {
        Ok(_) => {
            g.executor_inhibited = false;
            g.executor_inhibited_at = None;
            p.commit_start(prepared);
            p.set_lease_kind(LeaseKind::AppDeadman);
            ATT_OK
        }
        Err(reject) => {
            g.executor_inhibited = true;
            reject_to_att(reject)
        }
    }
}

fn handle_prog_commit(conn_handle: u16, action: u8) -> u8 {
    if action != PROG_COMMIT_LOAD_ONLY && !control::may_start_program() {
        return ATT_ERR_PROXY_ONLY;
    }
    let ProgramGuarded { mut p, mut g, program_now, now } = lock_program_guarded_at();
    commit_staged_in(conn_handle, action, &mut p, &mut g, program_now, now)
}

/// The body of a ProgCommit, in the caller's program and guarded holds
/// ([`ProgramGuarded`]). A Start refused for a normal exit in flight is
/// refused FIRST, so it changes nothing: the staged program stays staged (a
/// repeat after the exit commits it) and the staged weight and vest are not
/// applied. Split out so the test image can land the real commit inside a
/// pinned controller phase (`QT ble_takeover_mid_exit`).
pub(crate) fn commit_staged_in(
    conn_handle: u16,
    action: u8,
    p: &mut program_core::ProgramState,
    g: &mut crate::context::Guarded,
    program_now: Micros,
    now: Micros,
) -> u8 {
    if matches!(action, PROG_COMMIT_LOAD_AND_START | PROG_COMMIT_REPLACE_ACTIVE)
        && control::exit_in_progress(g)
    {
        return ATT_ERR_EXITING;
    }
    // A load that would stop a running program whose belt the stop cannot
    // zero is refused, and it is refused HERE, before the staging is
    // consumed, the weight and vest applied or the old program stopped
    // (porting lesson 25): the refused load leaves everything as it was.
    if action == PROG_COMMIT_LOAD_ONLY && p.running() && control::stop_belt_would_leave_motion(g) {
        return ATT_ERR_REFUSED;
    }
    let (prog, weight_lbs, vest_lbs) = match take_staged_program() {
        Ok(staged) => staged,
        Err(status) => return status,
    };
    if weight_lbs > 0 {
        session_runtime::set_user_metrics(weight_lbs, vest_lbs);
    }
    commit_in(conn_handle, action, prog, p, g, program_now, now)
}

/// The verified staged program, built on the heap (`Box`) rather than
/// `ble_hs`'s stack (~1 KB), with the staged weight and vest. Consumes the
/// staging buffer. Called in the program and guarded holds: `STAGED` (like
/// `session_runtime`'s metrics) is a leaf lock, never held while either of
/// those is taken.
fn take_staged_program() -> Result<(Box<Program>, u16, u16), u8> {
    let mut st = lock(&STAGED);
    if st.verify().is_none() {
        return Err(ATT_ERR_BAD_FORMAT);
    }
    let name = core::str::from_utf8(st.name_bytes()).unwrap_or("Workout");
    let mut prog = Box::new(Program::new(name, st.manual()));
    for iv in st.intervals_slice() {
        let iv_name = core::str::from_utf8(iv.name_bytes()).unwrap_or("");
        if !prog.push(Interval::new(
            iv_name,
            iv.duration_s as u32,
            SpeedTenths::new(iv.speed_tenths as i32),
            InclineHalfPct::new(iv.incline_half as i32),
        )) {
            return Err(ATT_ERR_BAD_FORMAT);
        }
    }
    let w = st.weight_lbs;
    let v = st.vest_lbs;
    st.reset();
    Ok((prog, w, v))
}

/// A ProgCommit with its staged program taken, in the caller's holds.
fn commit_in(
    conn_handle: u16,
    action: u8,
    prog: Box<Program>,
    p: &mut program_core::ProgramState,
    g: &mut crate::context::Guarded,
    program_now: Micros,
    now: Micros,
) -> u8 {
    match action {
        PROG_COMMIT_LOAD_ONLY => {
            // LOADING OVER A RUNNING PROGRAM STOPS IT, BELT AND ALL, in this
            // lock hold (bd precor-9_3x-y03s). `load` alone resets the program
            // to not-running and leaves the executor's lease commanding the
            // old speed until the executor's next tick sees the ended edge,
            // and a tick that never saw the program run sees no edge at all;
            // the Treddy heartbeat then renews that lease indefinitely. A
            // stop that leaves motion commanded refuses the load, as the retired HTTP
            // load did; `commit_staged_in` refuses that case before anything
            // changes, so this check is the backstop. With nothing running
            // the belt is not touched, so an FTMS peer's manual run keeps
            // going.
            if p.running() {
                let stop_plan = p.stop();
                if !stop_program_and_belt(g, stop_plan, now) {
                    return ATT_ERR_REFUSED;
                }
            }
            p.load(*prog);
            ATT_OK
        }
        PROG_COMMIT_LOAD_AND_START | PROG_COMMIT_REPLACE_ACTIVE => {
            // `commit_staged_in` refused an exit in flight before taking the
            // staged program, so it is never here.
            if action == PROG_COMMIT_REPLACE_ACTIVE && p.running() {
                let stop_plan = p.stop();
                let _ = stop_program_and_belt(g, stop_plan, now);
            }
            p.load(*prog);
            start_loaded_treddy(conn_handle, p, g, program_now, now)
        }
        _ => ATT_ERR_BAD_FORMAT,
    }
}

/// A Treddy QuickStart whose speed and incline are already in range.
pub(crate) struct QuickStartArgs {
    pub speed_tenths: i32,
    pub incline_half: i32,
    pub duration_min: u16,
    /// 0: keep the user's current metrics.
    pub weight_lbs: u16,
    pub vest_lbs: u16,
}

/// The body of a Treddy QuickStart, in the caller's program and guarded
/// holds ([`ProgramGuarded`]). Split out so the test image can land the real
/// command inside a pinned controller phase (`QT ble_takeover_mid_exit`).
pub(crate) fn quick_start_in(
    conn_handle: u16,
    p: &mut program_core::ProgramState,
    g: &mut crate::context::Guarded,
    program_now: Micros,
    now: Micros,
    args: QuickStartArgs,
) -> u8 {
    let QuickStartArgs { speed_tenths, incline_half, duration_min, weight_lbs, vest_lbs } = args;
    // A refusal changes nothing: checked before the command's weight and
    // vest are applied and before Quick Start replaces the loaded workout.
    if control::exit_in_progress(g) {
        return ATT_ERR_EXITING;
    }
    if weight_lbs > 0 {
        session_runtime::set_user_metrics(weight_lbs, vest_lbs);
    }
    let dur_s = (duration_min.clamp(1, 240) as u32) * 60;
    let mut prog = Box::new(Program::new("Quick Start", true));
    prog.push(Interval::new(
        "Run",
        dur_s,
        SpeedTenths::new(speed_tenths),
        InclineHalfPct::new(incline_half),
    ));
    p.load(*prog);
    start_loaded_treddy(conn_handle, p, g, program_now, now)
}

fn handle_set_motion(
    conn_handle: u16,
    speed: Option<SpeedTenths>,
    incline: Option<InclineHalfPct>,
) -> u8 {
    if control::PROXY_ONLY {
        return ATT_ERR_PROXY_ONLY;
    }
    let ProgramGuarded { mut p, mut g, program_now, now } = lock_program_guarded_at();
    set_motion_in(conn_handle, &mut p, &mut g, program_now, now, speed, incline)
}

/// The body of a Treddy SetSpeed / SetIncline, in the caller's program and
/// guarded holds with the two clock readings taken under them
/// ([`ProgramGuarded`]). Split out only so the test image can land the real
/// command inside a pinned controller phase (`QT ble_takeover_mid_exit`).
pub(crate) fn set_motion_in(
    conn_handle: u16,
    p: &mut program_core::ProgramState,
    g: &mut crate::context::Guarded,
    program_now: Micros,
    now: Micros,
    speed: Option<SpeedTenths>,
    incline: Option<InclineHalfPct>,
) -> u8 {
    // Speed 0 is always a Stop.
    if speed == Some(SpeedTenths::ZERO) {
        let plan = p.stop();
        return if stop_program_and_belt(g, plan, now) {
            ATT_OK
        } else {
            ATT_ERR_REFUSED
        };
    }

    if p.running() {
        if let Some(s) = speed {
            if !(MIN_SPEED_TENTHS..=MAX_SPEED_TENTHS).contains(&s.get()) {
                return ATT_ERR_REFUSED;
            }
        }
        if let Some(i) = incline {
            if !(0..=MAX_INCLINE_HALF).contains(&i.get()) {
                return ATT_ERR_REFUSED;
            }
        }
        let (cur_s, cur_i) = p
            .motion_of_current()
            .unwrap_or((SpeedTenths::new(MIN_SPEED_TENTHS), InclineHalfPct::ZERO));
        let target_s = speed.unwrap_or(cur_s);
        let target_i = incline.unwrap_or(cur_i);

        if p.paused() {
            if speed.is_some() {
                if console_has_belt(g) {
                    return ATT_ERR_CONSOLE_HAS_BELT;
                }
                if g.executor_inhibited {
                    return ATT_ERR_INHIBITED;
                }
                let prepared = p.prepare_resume(program_now);
                if prepared.plan().is_empty() {
                    return ATT_ERR_REFUSED;
                }
                if let Err(r) = apply_program_entry_treddy(
                    g,
                    conn_handle,
                    program_core::Plan::one(target_s, target_i),
                    now,
                    LeaseKind::AppDeadman,
                ) {
                    g.executor_inhibited = true;
                    return reject_to_att(r);
                }
                g.executor_inhibited = false;
                g.executor_inhibited_at = None;
                p.commit_resume(prepared);
                p.set_lease_kind(LeaseKind::AppDeadman);
            }
            if !p.split_for_manual(program_now, target_s, target_i) {
                let _ = p.set_override(target_s, target_i);
            }
            return ATT_OK;
        }

        if let Err(r) =
            control::command_program_motion_treddy(g, conn_handle, target_s, target_i, now, true)
        {
            return reject_to_att(r);
        }
        if !p.split_for_manual(program_now, target_s, target_i) {
            let _ = p.set_override(target_s, target_i);
        }
        return ATT_OK;
    }

    // No program running: positive speed creates a 60-Min Manual program under
    // AppDeadman; incline-only uses the manual lease.
    if let Some(s) = speed {
        if !(MIN_SPEED_TENTHS..=MAX_SPEED_TENTHS).contains(&s.get()) {
            return ATT_ERR_REFUSED;
        }
        // A refusal changes nothing: checked before the 60-Min Manual
        // replaces the loaded workout and before the inhibit is touched.
        if control::exit_in_progress(g) {
            return ATT_ERR_EXITING;
        }
        let inc = incline.unwrap_or(g.controller.incline_half_percent());
        let mut prog = Box::new(Program::new("60-Min Manual", true));
        prog.push(Interval::new("Manual", 3600, s, inc));
        p.load(*prog);
        let prepared = p.prepare_start(program_now, 0, 0);
        // `ensure_manual`: the tablet takes over an FTMS-held belt (bd
        // precor-9_3x-6qs4).
        match control::treddy_takeover(g, conn_handle, now, |g| {
            apply_program_entry_treddy(g, conn_handle, prepared.plan(), now, LeaseKind::AppDeadman)
        }) {
            Ok(_) => {
                g.executor_inhibited = false;
                g.executor_inhibited_at = None;
                p.commit_start(prepared);
                p.set_lease_kind(LeaseKind::AppDeadman);
                ATT_OK
            }
            Err(r) => {
                g.executor_inhibited = true;
                reject_to_att(r)
            }
        }
    } else if let Some(inc) = incline {
        let cur_s = g.controller.speed_tenths();
        match control::command_treddy(g, conn_handle, cur_s, inc, now) {
            Ok(()) => ATT_OK,
            Err(r) => reject_to_att(r),
        }
    } else {
        ATT_ERR_BAD_FORMAT
    }
}

fn handle_interval_op(conn_handle: u16, sub_op: u8, delta_s: i32) -> u8 {
    let ProgramGuarded { mut p, mut g, program_now, now } = lock_program_guarded_at();
    match sub_op {
        INTERVAL_OP_SKIP => {
            if !p.running() {
                return ATT_ERR_REFUSED;
            }
            let plan = p.skip(program_now);
            let ended = !p.running();
            match apply_plan(&mut g, plan, ended, now) {
                Ok(_) => ATT_OK,
                Err(r) => reject_to_att(r),
            }
        }
        INTERVAL_OP_PREV => {
            if !p.running() {
                return ATT_ERR_REFUSED;
            }
            let plan = p.prev(program_now);
            match apply_plan(&mut g, plan, false, now) {
                Ok(_) => ATT_OK,
                Err(r) => reject_to_att(r),
            }
        }
        INTERVAL_OP_EXTEND => {
            if p.extend_current(delta_s as i64) {
                ATT_OK
            } else {
                ATT_ERR_REFUSED
            }
        }
        INTERVAL_OP_ADJUST_DURATION => {
            if p.adjust_duration(delta_s as i64) {
                ATT_OK
            } else {
                ATT_ERR_REFUSED
            }
        }
        INTERVAL_OP_START_LOADED => {
            if !control::may_start_program() {
                return ATT_ERR_PROXY_ONLY;
            }
            start_loaded_treddy(conn_handle, &mut p, &mut g, program_now, now)
        }
        _ => ATT_ERR_BAD_FORMAT,
    }
}

fn handle_hrm_op(sub_op: u8, addr: &[u8]) -> u8 {
    match sub_op {
        HRM_OP_SCAN => {
            hr::post(hr::Command::Scan);
            ATT_OK
        }
        HRM_OP_FORGET => {
            hr::post(hr::Command::Forget);
            ATT_OK
        }
        HRM_OP_SELECT => {
            let Some(val) = hr::Addr::parse(addr) else {
                return ATT_ERR_BAD_FORMAT;
            };
            let known = hr::with(|s| {
                (0..s.scan.found)
                    .map(|i| s.scan.devices[i].addr)
                    .find(|a| a.val == val)
            });
            let Some(found) = known else {
                return ATT_ERR_REFUSED;
            };
            hr::post(hr::Command::Connect(found));
            ATT_OK
        }
        _ => ATT_ERR_BAD_FORMAT,
    }
}

// ---------------------------------------------------------------------------
// STATE_NOTIFY Frame Builder & Push
// ---------------------------------------------------------------------------

pub(crate) fn build_state_frame(conn_handle: u16) -> StateFrame {
    let observed = crate::bus::observed();
    let hr_snap = hr::snapshot();
    let sess = session_runtime::snapshot();
    let last_run_pending = session_runtime::last_completed_run().is_some();
    let (auth_req, auth_ok) = auth_status(conn_handle);

    let (
        running,
        paused,
        completed,
        manual,
        cur_iv,
        iv_elapsed_s,
        total_elapsed_s,
        total_duration_s,
        program_crc16,
        safe_mode,
        relay,
        fault,
        inhibited,
        tread_ok,
        console_fresh,
        emu_speed,
        emu_incline,
    ) = {
        let p = lock(&crate::CTX.program);
        let now = crate::CTX.clock.now();
        let (iv_el, tot_el) = p.live_elapsed(now);
        // Not `lock_program_guarded_at`: its window records the program-lock
        // reading a Start/Resume test compares against, and a frame read
        // must not overwrite it. Same window, same rule otherwise.
        #[cfg(feature = "qemu-test")]
        crate::qemu_test::treddy_race_window(now, false);
        let g = lock(&crate::CTX.guarded);
        // Console freshness is read with a clock sampled UNDER `guarded`
        // (precor-9_3x-7cw9): `now` above can be older than a console frame
        // stamped while this waited for the lock, and that negative age
        // would flicker a live console to "disconnected" in the app.
        let safety_now = crate::CTX.clock.now();
        (
            p.running(),
            p.paused(),
            p.completed(),
            p.is_manual(),
            p.current_interval().min(u8::MAX as usize) as u8,
            iv_el.clamp(0, u16::MAX as i64) as u16,
            tot_el.clamp(0, u32::MAX as i64) as u32,
            p.total_duration().clamp(0, u32::MAX as i64) as u32,
            session_runtime::program_crc16(p.program()),
            g.controller.mode(),
            g.controller.relay_cmd().get(),
            g.controller.fault_latched(),
            g.executor_inhibited,
            g.controller.tread_ok().get(),
            g.controller.console_is_fresh(safety_now),
            g.controller.speed_tenths().get().clamp(0, u16::MAX as i32) as u16,
            g.controller
                .incline_half_percent()
                .get()
                .clamp(i16::MIN as i32, i16::MAX as i32) as i16,
        )
    };

    let mode = if fault {
        MODE_FAULT
    } else {
        match safe_mode {
            SafeMode::Proxy => MODE_PROXY,
            SafeMode::EntryWaitGap | SafeMode::EntryWaitFeedback | SafeMode::Emulating => {
                MODE_EMULATE
            }
            SafeMode::ExitWaitGap | SafeMode::ExitWaitFeedback => MODE_EXITING,
        }
    };

    let mut flags: u16 = 0;
    if relay {
        flags |= STATE_FLAG_RELAY;
    }
    if fault {
        flags |= STATE_FLAG_FAULT;
    }
    if inhibited {
        flags |= STATE_FLAG_INHIBITED;
    }
    if tread_ok {
        flags |= STATE_FLAG_TREAD_OK;
    }
    if console_fresh {
        flags |= STATE_FLAG_CONSOLE_FRESH;
    }
    if running {
        flags |= STATE_FLAG_RUNNING;
    }
    if paused {
        flags |= STATE_FLAG_PAUSED;
    }
    if completed {
        flags |= STATE_FLAG_COMPLETED;
    }
    if hr_snap.connected {
        flags |= STATE_FLAG_HRM_CONNECTED;
    }
    if last_run_pending {
        flags |= STATE_FLAG_LAST_RUN_PENDING;
    }
    if manual {
        flags |= STATE_FLAG_MANUAL;
    }
    if auth_req {
        flags |= STATE_FLAG_AUTH_REQUIRED;
    }
    if auth_ok {
        flags |= STATE_FLAG_AUTH_OK;
    }
    if session_runtime::ftms_override_allowed() {
        flags |= STATE_FLAG_FTMS_OVERRIDE;
    }

    let (bus_speed_tenths, bus_incline_half) = match observed {
        Some((s, i)) => (
            s.get().clamp(0, i16::MAX as i32) as i16,
            i.get().clamp(i16::MIN as i32, i16::MAX as i32) as i16,
        ),
        None => (-1, -1),
    };

    let seq = STATE_SEQ.fetch_add(1, Ordering::Relaxed);
    StateFrame {
        mode,
        flags,
        state_seq: seq,
        last_cmd_seq_ack: LAST_CMD_SEQ_ACK.load(Ordering::Relaxed),
        motor_err_code: 0,
        emu_speed_tenths: emu_speed,
        emu_incline_half: emu_incline,
        bus_speed_tenths,
        bus_incline_half,
        hr_bpm: hr_snap.bpm.min(u8::MAX as u16) as u8,
        cur_interval: cur_iv,
        iv_elapsed_s,
        total_elapsed_s,
        total_duration_s,
        session_elapsed_s: sess.elapsed_s,
        distance_mm: sess.distance_mm,
        vert_tenths_ft: sess.vert_tenths_ft.min(u16::MAX as u32) as u16,
        calories: (sess.calories / 10).min(u16::MAX as u32) as u16,
        program_crc16,
    }
}

/// Push a 44-byte `STATE_NOTIFY` frame to every subscribed Treddy peer.
pub(crate) fn push_state_all() {
    let h = state_notify_handle();
    if h == 0 {
        return;
    }
    let peers = super::ftms::treddy_state_subscribers();
    for conn in peers.into_iter().flatten() {
        let frame = build_state_frame(conn);
        let mut buf = [0u8; STATE_FRAME_LEN];
        frame.encode(&mut buf);
        super::ftms::notify_raw(conn, h, &buf);
    }
}

/// Send an `OTA_CTRL` notification/indication ack to `conn_handle`.
pub(crate) fn notify_ota_ctrl(conn_handle: u16, data: &[u8]) {
    // Test image only: QEMU has no radio, so a scenario receives the ack here.
    #[cfg(feature = "qemu-test")]
    crate::qemu_test::ext::ota::tap_ack(conn_handle, data);
    let h = ota_ctrl_handle();
    if h == 0 {
        return;
    }
    super::ftms::notify_raw(conn_handle, h, data);
}

// ---------------------------------------------------------------------------
// BULK_STREAM Rendering & Chunked Delivery
// ---------------------------------------------------------------------------

fn safe_mode_str(m: SafeMode) -> &'static str {
    match m {
        SafeMode::Proxy => "proxy",
        SafeMode::EntryWaitGap => "entry_wait_gap",
        SafeMode::EntryWaitFeedback => "entry_wait_feedback",
        SafeMode::Emulating => "emulate",
        SafeMode::ExitWaitGap => "exit_wait_gap",
        SafeMode::ExitWaitFeedback => "exit_wait_feedback",
    }
}

fn push_indexed_event_vec(out: &mut Vec<u8>, first: &mut bool, idx: u64, text: &str) {
    if !*first {
        out.push(b',');
    }
    *first = false;
    let mut prefix = FixedStr::<24>::new();
    let _ = write!(prefix, "\"#{idx}:");
    out.extend_from_slice(prefix.as_bytes());
    for &b in text.as_bytes() {
        match b {
            b'"' => out.extend_from_slice(br#"\""#),
            b'\\' => out.extend_from_slice(br#"\\"#),
            0x20..=0x7e => out.push(b),
            _ => out.push(b'?'),
        }
    }
    out.push(b'"');
}

fn render_log_json(max_lines: usize) -> Vec<u8> {
    let lines = if max_lines == 0 { 50 } else { max_lines.min(200) };
    let (mut cursor, dropped) = crate::log::read_begin(lines);
    let non_empty = !cursor.is_done();

    let mut out = Vec::with_capacity(1024);
    let mut build = FixedStr::<160>::new();
    let _ = write!(build, r#"{{"build":{{"commit":"{}","elf":""#, crate::log::BUILD_ID);
    for b in crate::log::elf_sha256() {
        let _ = write!(build, "{b:02x}");
    }
    let _ = write!(build, r#""}},"lines":[{}"#, if non_empty { "\"" } else { "" });
    out.extend_from_slice(build.as_bytes());
    let mut tmp = [0u8; 256];
    while !cursor.is_done() {
        let n = crate::log::read_chunk(&mut cursor, &mut tmp);
        out.extend_from_slice(&tmp[..n]);
    }

    let (
        running,
        paused,
        mode_name,
        spd_tenths,
        inc_half,
        fault,
        inhibited,
        deadman_exp,
        crit_total,
        ev_total,
    ) = {
        let p = lock(&crate::CTX.program);
        let g = lock(&crate::CTX.guarded);
        (
            p.running(),
            p.paused(),
            safe_mode_str(g.controller.mode()),
            g.controller.speed_tenths().get(),
            g.controller.incline_half_percent().get(),
            g.controller.fault_latched(),
            g.executor_inhibited,
            g.app_deadman_expiries,
            g.controller.critical_event_count(),
            g.controller.event_count(),
        )
    };

    let mut mid = FixedStr::<256>::new();
    let _ = write!(
        mid,
        r#"{}],"dropped":{},"safety":{{"mode":"{}","spd_tenths":{},"inc_half":{},"fault":{},"inhibited":{},"running":{},"paused":{},"deadman_expiries":{},"critical_total":{},"event_total":{}}},"critical_events":["#,
        if non_empty { "\"" } else { "" },
        dropped,
        mode_name,
        spd_tenths,
        inc_half,
        fault,
        inhibited,
        running,
        paused,
        deadman_exp,
        crit_total,
        ev_total,
    );
    out.extend_from_slice(mid.as_bytes());

    let mut first = true;
    for slot in 0..16usize {
        let item = {
            let g = lock(&crate::CTX.guarded);
            let res = g.controller.critical_events().nth(slot).map(|(idx, txt)| {
                let mut copy = FixedStr::<64>::new();
                copy.push_str(txt);
                (idx, copy)
            });
            res
        };
        let Some((idx, txt)) = item else {
            break;
        };
        push_indexed_event_vec(&mut out, &mut first, idx, txt.as_str());
    }

    out.extend_from_slice(br#"],"recent_events":["#);
    let start_ev = ev_total.saturating_sub(16);
    first = true;
    for idx in start_ev..ev_total {
        let item = {
            let g = lock(&crate::CTX.guarded);
            g.controller.event_at(idx).map(|txt| {
                let mut copy = FixedStr::<64>::new();
                copy.push_str(txt);
                copy
            })
        };
        if let Some(txt) = item {
            push_indexed_event_vec(&mut out, &mut first, idx, txt.as_str());
        }
    }

    let (fl_lo, fl_hi, fl_dropped) = crate::log::flight_range(128);
    let mut fl_head = FixedStr::<64>::new();
    let _ = write!(fl_head, r#"],"flight_dropped":{},"flight":["#, fl_dropped);
    out.extend_from_slice(fl_head.as_bytes());

    first = true;
    let mut fl_buf = [0u8; 48];
    for seq in fl_lo..fl_hi {
        let Some(n) = crate::log::flight_item(seq, &mut fl_buf) else {
            continue;
        };
        if !first {
            out.push(b',');
        }
        first = false;
        out.push(b'"');
        out.extend_from_slice(&fl_buf[..n]);
        out.push(b'"');
    }
    out.extend_from_slice(b"]}");
    out
}

fn render_prog_json() -> Vec<u8> {
    let mut s = String::with_capacity(512);
    let p = lock(&crate::CTX.program);
    let now = crate::CTX.clock.now();
    let _ = program_core::json::write_state_at_with_lead(&mut s, &p, now, "");
    s.into_bytes()
}

fn render_hrm_json() -> Vec<u8> {
    let snap = hr::snapshot();
    let mut s = String::with_capacity(256);
    let _ = write!(
        s,
        r#"{{"heart_rate":{},"connected":{},"device":"{}","address":"{}","scanning":{},"available_devices":["#,
        snap.bpm,
        snap.connected,
        snap.name.as_str(),
        snap.addr_str(),
        snap.scanning,
    );
    for i in 0..snap.found {
        let d = &snap.devices[i];
        let mut txt = [0u8; hr::ADDR_TEXT_LEN];
        let n = d.addr.text(&mut txt);
        let addr = core::str::from_utf8(&txt[..n]).unwrap_or("");
        let _ = write!(
            s,
            r#"{}{{"address":"{}","name":"{}","rssi":{}}}"#,
            if i == 0 { "" } else { "," },
            addr,
            d.name.as_str(),
            d.rssi
        );
    }
    s.push_str("]}");
    s.into_bytes()
}

fn render_last_run_json() -> Vec<u8> {
    let mut s = String::with_capacity(192);
    match session_runtime::last_completed_run() {
        None => s.push_str(r#"{"run_seq":0}"#),
        Some(r) => {
            let _ = write!(
                s,
                r#"{{"run_seq":{},"end_reason":"{}","program_crc16":{},"cur_iv":{},"iv_elapsed_s":{},"elapsed_s":{},"distance_mm":{},"vert_tenths_ft":{},"calories_tenths":{}}}"#,
                r.run_seq,
                r.end_reason.as_str(),
                r.program_crc16,
                r.cur_iv,
                r.iv_elapsed_s,
                r.elapsed_s,
                r.distance_mm,
                r.vert_tenths_ft,
                r.calories,
            );
        }
    }
    s.into_bytes()
}

fn render_bulk(req: BulkReq) -> Vec<u8> {
    match req.kind {
        BULK_KIND_LOG_JSON => render_log_json(req.arg as usize),
        BULK_KIND_PROG_JSON => render_prog_json(),
        BULK_KIND_HRM_JSON => render_hrm_json(),
        BULK_KIND_LAST_RUN_JSON => render_last_run_json(),
        _ => br#"{"error":"unknown_bulk_kind"}"#.to_vec(),
    }
}

/// Drain any pending `BULK_STREAM` request on `ble::run` (off `ble_hs`),
/// streaming chunked notifications `[req_id, chunk_idx, flags, utf8[..236]]`.
pub(crate) fn drain_bulk() {
    let Some((conn_handle, req)) = lock(&PENDING_BULK).take() else {
        return;
    };
    let data = render_bulk(req);
    let h = bulk_stream_handle();
    if h == 0 {
        return;
    }
    let mut offset = 0usize;
    let mut chunk_idx = 0u16;
    let mut pkt = [0u8; BULK_CHUNK_HEADER_LEN + BULK_CHUNK_PAYLOAD_MAX];
    loop {
        let end = (offset + BULK_CHUNK_PAYLOAD_MAX).min(data.len());
        let eof = end >= data.len();
        if let Some(n) =
            treddy::encode_bulk_chunk(req.req_id, chunk_idx, eof, &data[offset..end], &mut pkt)
        {
            super::ftms::notify_raw(conn_handle, h, &pkt[..n]);
        }
        if eof {
            break;
        }
        offset = end;
        chunk_idx = chunk_idx.wrapping_add(1);
    }
}

/// Read the next `BULK_STREAM` chunk into `out` (used by `QT ble_gatt_r <conn> 4`
/// so QEMU tests can read back full multi-chunk `LogJson` / `ProgJson` / etc.).
fn read_bulk_chunk(out: &mut [u8]) -> Result<usize, u8> {
    if let Some((_, req)) = lock(&PENDING_BULK).take() {
        let data = render_bulk(req);
        let mut resp = lock(&BULK_RESP);
        resp.req_id = req.req_id;
        resp.data = data;
        resp.offset = 0;
        resp.chunk_idx = 0;
        resp.done = false;
    }
    let mut resp = lock(&BULK_RESP);
    if resp.done {
        return Ok(0);
    }
    let max_payload = out
        .len()
        .saturating_sub(BULK_CHUNK_HEADER_LEN)
        .min(BULK_CHUNK_PAYLOAD_MAX);
    if max_payload == 0 {
        return Err(ATT_ERR_BAD_FORMAT);
    }
    let end = (resp.offset + max_payload).min(resp.data.len());
    let eof = end >= resp.data.len();
    let n = treddy::encode_bulk_chunk(
        resp.req_id,
        resp.chunk_idx,
        eof,
        &resp.data[resp.offset..end],
        out,
    )
    .ok_or(ATT_ERR_BAD_FORMAT)?;
    resp.offset = end;
    resp.chunk_idx = resp.chunk_idx.wrapping_add(1);
    if eof {
        resp.done = true;
    }
    Ok(n)
}
