//! 4 KB-window authenticated BLE OTA + dedicated `ota_worker` task (prio 2,
//! WDT-exempt).
//!
//! # Architecture
//!
//! * `ble_hs` (prio 21) NEVER runs HMAC, SHA-256, CRC-32, or flash writes.
//!   `OTA_DATA` writes land directly into a static 4096 B window buffer via
//!   `try_lock` (zero blocking on `ble_hs`). `OTA_CTRL` writes enqueue a single
//!   `PendingOp` and wake `ota_worker` (prio 2, strictly below `ble::run` prio 3
//!   and `supervisor` prio 4).
//! * `K_ota = SHA256("treddy-ble-ota-v1" || raw_otatok)` is derived once at
//!   boot from the `otatok` NVS partition (`esp32tap` / `ota_token`) and
//!   `raw_otatok` is volatile-zeroized immediately.
//! * `confirm_boot_now()` runs on `ota_worker` (never on `ble_hs`) once
//!   NimBLE `on_sync()` + `start_advertising() == Started` completes.
//! * Lock order: `OTA_STATE` -> `WINDOW_BUF` -> `program` -> `guarded`.

use crate::context::{lock, FirmwareContext};
use crate::{logi, logw};
use ble_core::treddy::{
    self, ct_eq32, derive_ota_key, ota_begin_hmac, OtaCtrlAck, OtaCtrlCmd, OtaCtrlRead,
    OtaDataChunk, Sha256, ATT_ERR_AUTH_REQUIRED, ATT_ERR_BAD_FORMAT, ATT_ERR_BUSY,
    ATT_ERR_NOT_OWNER, ATT_OK, OTA_ACK_ABORT, OTA_ACK_COMMIT, OTA_ACK_SYNC_WINDOW,
    OTA_CTRL_READ_LEN, OTA_STATE_COMMITTED, OTA_STATE_IDLE, OTA_STATE_RECEIVING,
    OTA_STATE_VERIFYING, OTA_WINDOW_SIZE,
};
use core::ffi::CStr;
use core::sync::atomic::{AtomicBool, AtomicU8, Ordering};
use esp_idf_sys as sys;
use std::sync::{Condvar, Mutex};

/// Stack and priority for `ota_worker` (`main.rs` + `tasks/mod.rs` WDT matrix).
/// Priority 2 is strictly below `ble::run` (3) and `supervisor` (4).
pub const STACK_BYTES: usize = 6144;
pub const PRIORITY: u8 = 2;

const OTA_ACK_BEGIN: u8 = 0x81;
const IMAGE_MIN: u32 = 64 * 1024;
const RESTART_DRAIN_MS: u32 = 250;
const AUTH_LOCKOUT_US: i64 = 5_000_000;
const AUTH_MAX_FAILS: u8 = 3;

const TOKEN_PART: &CStr = c"otatok";
const TOKEN_NS: &CStr = c"esp32tap";
const TOKEN_KEY: &CStr = c"ota_token";
const TOKEN_BYTES: usize = 32;

/// The QEMU test build's banner (`main.rs`), stored with every byte + 1 so
/// production/hardware images never contain the plain-text banner string.
const TEST_MARK: [u8; 24] = {
    let plain = *b"esp32tap QEMU-TEST build";
    let mut enc = [0u8; 24];
    let mut i = 0;
    while i < 24 {
        enc[i] = plain[i] + 1;
        i += 1;
    }
    enc
};
const RUNNING_IS_TEST: bool = cfg!(feature = "qemu-test");

fn mark_step(matched: u8, b: u8) -> u8 {
    let m = usize::from(matched);
    if m >= TEST_MARK.len() {
        return matched;
    }
    if b.wrapping_add(1) == TEST_MARK[m] {
        (m + 1) as u8
    } else if b.wrapping_add(1) == TEST_MARK[0] {
        1
    } else {
        0
    }
}

fn wipe(buf: &mut [u8]) {
    for b in buf.iter_mut() {
        // SAFETY: `b` is a live exclusive reference into `buf`; volatile store
        // prevents the compiler from eliding the zeroization of secret material.
        unsafe { core::ptr::write_volatile(b, 0) };
    }
}

fn fill_random(out: &mut [u8]) {
    // SAFETY: `out` is a live exclusive buffer of `out.len()` bytes; IDF fills
    // it from the hardware RNG and retains no pointer.
    unsafe { sys::esp_fill_random(out.as_mut_ptr() as *mut core::ffi::c_void, out.len()) };
}

fn load_ota_key() -> Option<[u8; 32]> {
    // SAFETY: `TOKEN_PART` is a `'static` NUL-terminated label.
    if unsafe { sys::nvs_flash_init_partition(TOKEN_PART.as_ptr()) } != sys::ESP_OK {
        return None;
    }
    let mut h: sys::nvs_handle_t = 0;
    // SAFETY: partition and namespace are `'static` literals; `h` is written on success.
    let rc = unsafe {
        sys::nvs_open_from_partition(
            TOKEN_PART.as_ptr(),
            TOKEN_NS.as_ptr(),
            sys::nvs_open_mode_t_NVS_READONLY,
            &mut h,
        )
    };
    let mut raw = [0u8; TOKEN_BYTES + 1];
    let key = if rc == sys::ESP_OK {
        let got = crate::hal::nvs::read(h, TOKEN_KEY, &mut raw);
        crate::hal::nvs::close(h);
        match got {
            Some(TOKEN_BYTES) => {
                let mut exact = [0u8; TOKEN_BYTES];
                exact.copy_from_slice(&raw[..TOKEN_BYTES]);
                let k = derive_ota_key(&exact);
                wipe(&mut exact);
                Some(k)
            }
            _ => None,
        }
    } else {
        None
    };
    wipe(&mut raw);
    // SAFETY: `TOKEN_PART` is a `'static` label; no handle remains open.
    unsafe { sys::nvs_flash_deinit_partition(TOKEN_PART.as_ptr()) };
    key
}

struct WindowBuf {
    data: [u8; OTA_WINDOW_SIZE],
    high_water: usize,
}

impl WindowBuf {
    const fn new() -> Self {
        Self {
            data: [0u8; OTA_WINDOW_SIZE],
            high_water: 0,
        }
    }
}

static WINDOW_BUF: Mutex<WindowBuf> = Mutex::new(WindowBuf::new());

#[derive(Clone, Copy)]
enum PendingOp {
    Begin {
        conn_handle: u16,
        total_size: u32,
        image_sha256: [u8; 32],
        hmac: [u8; 32],
    },
    SyncWindow {
        conn_handle: u16,
        offset: u32,
        win_len: u16,
        win_crc32: u32,
    },
    Commit {
        conn_handle: u16,
    },
    Abort {
        conn_handle: u16,
        notify: bool,
    },
}

struct OtaState {
    k_ota: Option<[u8; 32]>,
    key_loaded: bool,
    nonce: [u8; 16],
    state: u8,
    refusal: u8,
    owner_conn: Option<u16>,
    total_size: u32,
    received: u32,
    expected_sha256: [u8; 32],
    sha256: Sha256,
    mark: u8,
    ota_handle: sys::esp_ota_handle_t,
    update_part: usize, // *const sys::esp_partition_t
    staged_part: usize,
    fail_count: u8,
    lockout_until_us: i64,
    pending: Option<PendingOp>,
}

impl OtaState {
    const fn new() -> Self {
        Self {
            k_ota: None,
            key_loaded: false,
            nonce: [0u8; 16],
            state: OTA_STATE_IDLE,
            refusal: 0,
            owner_conn: None,
            total_size: 0,
            received: 0,
            expected_sha256: [0u8; 32],
            sha256: Sha256::new(),
            mark: 0,
            ota_handle: 0,
            update_part: 0,
            staged_part: 0,
            fail_count: 0,
            lockout_until_us: 0,
            pending: None,
        }
    }
}

static OTA_STATE: Mutex<OtaState> = Mutex::new(OtaState::new());
static OTA_WAKE: Condvar = Condvar::new();
static CONFIRM_BOOT_PENDING: AtomicBool = AtomicBool::new(false);
static BOOT_CONFIRMED: AtomicU8 = AtomicU8::new(0);
static RUNNING_SLOT_ID: AtomicU8 = AtomicU8::new(0);

/// Schedule `esp_ota_mark_app_valid_cancel_rollback()` on `ota_worker`
/// (off `ble_hs`), called once `on_sync()` + `start_advertising()` succeeds.
pub fn request_confirm_boot() {
    if !CONFIRM_BOOT_PENDING.swap(true, Ordering::AcqRel) {
        OTA_WAKE.notify_one();
    }
}

/// Return the current 16-byte random challenge nonce (also shared with
/// `AuthSession` when control auth is provisioned).
pub fn current_nonce() -> [u8; 16] {
    let mut st = lock(&OTA_STATE);
    if st.nonce == [0u8; 16] {
        fill_random(&mut st.nonce);
    }
    st.nonce
}

/// Read the 24-byte `OTA_CTRL` status + challenge nonce (safe on `ble_hs`).
pub fn read_ctrl(out: &mut [u8]) -> Result<usize, u8> {
    if out.len() < OTA_CTRL_READ_LEN {
        return Err(ATT_ERR_BAD_FORMAT);
    }
    let mut st = lock(&OTA_STATE);
    if st.nonce == [0u8; 16] {
        fill_random(&mut st.nonce);
    }
    let frame = OtaCtrlRead {
        state: st.state,
        refusal: st.refusal,
        slot: RUNNING_SLOT_ID.load(Ordering::Relaxed),
        confirmed: BOOT_CONFIRMED.load(Ordering::Relaxed),
        received: st.received,
        nonce: st.nonce,
    };
    let mut tmp = [0u8; OTA_CTRL_READ_LEN];
    frame.encode(&mut tmp);
    out[..OTA_CTRL_READ_LEN].copy_from_slice(&tmp);
    Ok(OTA_CTRL_READ_LEN)
}

/// Handle one `OTA_DATA` (`char_id = 6`) Write Without Response packet on
/// `ble_hs`. Copies directly into the static 4096 B window buffer with zero
/// flash work and zero blocking (`try_lock`).
pub fn write_data(conn_handle: u16, payload: &[u8]) -> u8 {
    let Some(chunk) = OtaDataChunk::parse(payload) else {
        return ATT_ERR_BAD_FORMAT;
    };
    let st = match OTA_STATE.try_lock() {
        Ok(g) => g,
        Err(_) => return ATT_ERR_BUSY,
    };
    if st.state != OTA_STATE_RECEIVING || st.owner_conn != Some(conn_handle) {
        return ATT_ERR_NOT_OWNER;
    }
    drop(st);

    let mut win = match WINDOW_BUF.try_lock() {
        Ok(g) => g,
        Err(_) => return ATT_ERR_BUSY,
    };
    let start = chunk.win_rel_offset as usize;
    let end = start + chunk.data.len();
    win.data[start..end].copy_from_slice(chunk.data);
    if end > win.high_water {
        win.high_water = end;
    }
    ATT_OK
}

/// Handle one `OTA_CTRL` (`char_id = 5`) write on `ble_hs`. Parses the command
/// and signals `ota_worker`; never runs crypto or flash work on `ble_hs`.
pub fn write_ctrl(conn_handle: u16, payload: &[u8]) -> u8 {
    let Some(cmd) = OtaCtrlCmd::parse(payload) else {
        return ATT_ERR_BAD_FORMAT;
    };
    let mut st = lock(&OTA_STATE);
    if st.pending.is_some() {
        return ATT_ERR_BUSY;
    }
    let op = match cmd {
        OtaCtrlCmd::Begin {
            total_size,
            image_sha256,
            hmac,
        } => {
            if st.state != OTA_STATE_IDLE {
                return ATT_ERR_BUSY;
            }
            PendingOp::Begin {
                conn_handle,
                total_size,
                image_sha256,
                hmac,
            }
        }
        OtaCtrlCmd::SyncWindow {
            offset,
            win_len,
            win_crc32,
        } => {
            if st.state != OTA_STATE_RECEIVING || st.owner_conn != Some(conn_handle) {
                return ATT_ERR_NOT_OWNER;
            }
            PendingOp::SyncWindow {
                conn_handle,
                offset,
                win_len,
                win_crc32,
            }
        }
        OtaCtrlCmd::Commit => {
            if (st.state != OTA_STATE_RECEIVING && st.state != OTA_STATE_VERIFYING)
                || st.owner_conn != Some(conn_handle)
            {
                return ATT_ERR_NOT_OWNER;
            }
            PendingOp::Commit { conn_handle }
        }
        OtaCtrlCmd::Abort => {
            if st.owner_conn.is_some() && st.owner_conn != Some(conn_handle) {
                return ATT_ERR_NOT_OWNER;
            }
            PendingOp::Abort {
                conn_handle,
                notify: true,
            }
        }
    };
    st.pending = Some(op);
    drop(st);
    OTA_WAKE.notify_one();
    ATT_OK
}

/// Abort an in-flight BLE OTA session if its owning peer disconnects.
pub fn on_disconnect(conn_handle: u16) {
    let mut st = lock(&OTA_STATE);
    if st.owner_conn == Some(conn_handle) && st.state != OTA_STATE_IDLE {
        st.pending = Some(PendingOp::Abort {
            conn_handle,
            notify: false,
        });
        drop(st);
        OTA_WAKE.notify_one();
    }
}

fn is_busy() -> bool {
    let p = lock(&crate::CTX.program);
    let g = lock(&crate::CTX.guarded);
    busy_locked(&p, &g)
}

fn busy_locked(p: &program_core::ProgramState, g: &crate::context::Guarded) -> bool {
    g.controller.speed_tenths().get() > 0
        || crate::bus::observed().is_some_and(|(s, _)| s.get() > 0)
        || p.running()
}

fn restart_blocked(p: &program_core::ProgramState, g: &crate::context::Guarded) -> bool {
    busy_locked(p, g) || g.controller.relay_cmd().get()
}

fn send_ack(conn_handle: u16, ack_op: u8, status: u8, received: u32) {
    let ack = OtaCtrlAck {
        ack_op,
        status,
        received,
    }
    .encode();
    crate::ble::treddy::notify_ota_ctrl(conn_handle, &ack);
}

fn running_partition_info() -> (u8, bool) {
    // SAFETY: argument-free IDF partition lookup returning a `'static` pointer.
    let running = unsafe { sys::esp_ota_get_running_partition() };
    if running.is_null() {
        return (0, false);
    }
    // SAFETY: `running` is non-null and points to IDF's static partition table.
    let subtype = unsafe { (*running).subtype };
    let slot_id = match subtype {
        sys::esp_partition_subtype_t_ESP_PARTITION_SUBTYPE_APP_OTA_0 => 0,
        sys::esp_partition_subtype_t_ESP_PARTITION_SUBTYPE_APP_OTA_1 => 1,
        _ => 2,
    };
    let mut state: sys::esp_ota_img_states_t = 0;
    // SAFETY: `running` is valid and `state` is a live exclusive local.
    let rc = unsafe { sys::esp_ota_get_state_partition(running, &mut state) };
    let pending =
        rc == sys::ESP_OK && state == sys::esp_ota_img_states_t_ESP_OTA_IMG_PENDING_VERIFY;
    (slot_id, pending)
}

/// Say, once per boot, which OTA slot (if any) the bootloader last rolled
/// back: an image that reset before it confirmed. Without this a rolled-back
/// update is visible only as the slot it did not boot from. Logged, so it
/// reaches a BLE client through LogJson.
fn report_rollback() {
    // SAFETY: argument-free IDF lookup; null when no slot was ever rolled back.
    let invalid = unsafe { sys::esp_ota_get_last_invalid_partition() };
    if invalid.is_null() {
        return;
    }
    // SAFETY: non-null, so a live entry of IDF's static partition table.
    let subtype = unsafe { (*invalid).subtype };
    match subtype {
        sys::esp_partition_subtype_t_ESP_PARTITION_SUBTYPE_APP_OTA_0 => {
            logw!("ota_ble: the image in ota_0 was rolled back")
        }
        sys::esp_partition_subtype_t_ESP_PARTITION_SUBTYPE_APP_OTA_1 => {
            logw!("ota_ble: the image in ota_1 was rolled back")
        }
        _ => logw!("ota_ble: an image was rolled back (subtype {})", subtype),
    }
}

fn confirm_boot_now() {
    let (slot, pending) = running_partition_info();
    RUNNING_SLOT_ID.store(slot, Ordering::Relaxed);
    if !pending {
        BOOT_CONFIRMED.store(1, Ordering::Relaxed);
        return;
    }
    // SAFETY: argument-free IDF call marking the running OTA image valid.
    let rc = unsafe { sys::esp_ota_mark_app_valid_cancel_rollback() };
    if rc == sys::ESP_OK {
        BOOT_CONFIRMED.store(1, Ordering::Relaxed);
        logi!("ota_ble: confirmed running slot {}", slot);
    } else {
        logw!("ota_ble: confirm_boot failed (err {})", rc);
    }
}

fn image_len(slot: *const sys::esp_partition_t) -> Option<u32> {
    if slot.is_null() {
        return None;
    }
    // SAFETY: `slot` is a live IDF partition descriptor; `pos` and `md` are live locals.
    let (pos, mut md) = unsafe {
        (
            sys::esp_partition_pos_t {
                offset: (*slot).address,
                size: (*slot).size,
            },
            sys::esp_image_metadata_t::default(),
        )
    };
    // SAFETY: `pos` and `md` are live locals read/written synchronously by IDF.
    let rc = unsafe { sys::esp_image_get_metadata(&pos, &mut md) };
    (rc == sys::ESP_OK).then_some(md.image_len)
}

fn abort_handle(st: &mut OtaState) {
    if st.ota_handle != 0 {
        let h = st.ota_handle;
        st.ota_handle = 0;
        // SAFETY: `h` is an open handle from `esp_ota_begin` and is consumed once.
        unsafe { sys::esp_ota_abort(h) };
    }
    st.state = OTA_STATE_IDLE;
    st.owner_conn = None;
    st.total_size = 0;
    st.received = 0;
    st.mark = 0;
    st.update_part = 0;
    st.staged_part = 0;
    fill_random(&mut st.nonce);
}

fn handle_begin(
    conn_handle: u16,
    total_size: u32,
    image_sha256: [u8; 32],
    hmac: [u8; 32],
) {
    let now_us = crate::CTX.clock.now().get();
    let mut st = lock(&OTA_STATE);
    if now_us < st.lockout_until_us {
        st.refusal = ATT_ERR_AUTH_REQUIRED;
        #[cfg(feature = "qemu-test")]
        crate::qemu_test::ext::ota::tap_auth(conn_handle, now_us, st.lockout_until_us, "lockout");
        drop(st);
        send_ack(conn_handle, OTA_ACK_BEGIN, ATT_ERR_AUTH_REQUIRED, 0);
        return;
    }
    let Some(k_ota) = st.k_ota else {
        st.refusal = ATT_ERR_AUTH_REQUIRED;
        #[cfg(feature = "qemu-test")]
        crate::qemu_test::ext::ota::tap_auth(conn_handle, now_us, st.lockout_until_us, "no_token");
        drop(st);
        logw!("ota_ble: BEGIN refused — no otatok provisioned");
        send_ack(conn_handle, OTA_ACK_BEGIN, ATT_ERR_AUTH_REQUIRED, 0);
        return;
    };
    let expected = ota_begin_hmac(&k_ota, &st.nonce, total_size, &image_sha256);
    if !ct_eq32(&expected, &hmac) {
        st.fail_count = st.fail_count.saturating_add(1);
        if st.fail_count >= AUTH_MAX_FAILS {
            st.lockout_until_us = now_us.saturating_add(AUTH_LOCKOUT_US);
            st.fail_count = 0;
        }
        fill_random(&mut st.nonce);
        st.refusal = ATT_ERR_AUTH_REQUIRED;
        #[cfg(feature = "qemu-test")]
        crate::qemu_test::ext::ota::tap_auth(conn_handle, now_us, st.lockout_until_us, "bad_mac");
        drop(st);
        logw!("ota_ble: BEGIN refused — bad HMAC");
        send_ack(conn_handle, OTA_ACK_BEGIN, ATT_ERR_AUTH_REQUIRED, 0);
        return;
    }
    st.fail_count = 0;
    fill_random(&mut st.nonce);
    #[cfg(feature = "qemu-test")]
    crate::qemu_test::ext::ota::tap_auth(conn_handle, now_us, st.lockout_until_us, "authenticated");

    if is_busy() {
        st.refusal = ATT_ERR_BUSY;
        drop(st);
        send_ack(conn_handle, OTA_ACK_BEGIN, ATT_ERR_BUSY, 0);
        return;
    }
    let (_, pending_verify) = running_partition_info();
    if pending_verify {
        st.refusal = ATT_ERR_BUSY;
        drop(st);
        logw!("ota_ble: BEGIN refused — running image is PENDING_VERIFY");
        send_ack(conn_handle, OTA_ACK_BEGIN, ATT_ERR_BUSY, 0);
        return;
    }

    // SAFETY: NULL selects the inactive OTA slot from IDF's static partition table.
    let part = unsafe { sys::esp_ota_get_next_update_partition(core::ptr::null()) };
    if part.is_null() {
        st.refusal = ATT_ERR_BAD_FORMAT;
        drop(st);
        send_ack(conn_handle, OTA_ACK_BEGIN, ATT_ERR_BAD_FORMAT, 0);
        return;
    }
    // SAFETY: `part` is non-null and points to IDF's static partition descriptor.
    let part_size = unsafe { (*part).size };
    if total_size < IMAGE_MIN || total_size > part_size {
        st.refusal = ATT_ERR_BAD_FORMAT;
        drop(st);
        send_ack(conn_handle, OTA_ACK_BEGIN, ATT_ERR_BAD_FORMAT, 0);
        return;
    }

    let mut handle: sys::esp_ota_handle_t = 0;
    // SAFETY: `part` is valid; `OTA_WITH_SEQUENTIAL_WRITES` defers erases to
    // paced writes; `handle` is written on `ESP_OK`.
    let rc = unsafe {
        sys::esp_ota_begin(
            part,
            sys::OTA_WITH_SEQUENTIAL_WRITES as usize,
            &mut handle,
        )
    };
    if rc != sys::ESP_OK {
        st.refusal = ATT_ERR_BUSY;
        drop(st);
        logw!("ota_ble: esp_ota_begin failed (err {})", rc);
        send_ack(conn_handle, OTA_ACK_BEGIN, ATT_ERR_BUSY, 0);
        return;
    }

    st.state = OTA_STATE_RECEIVING;
    st.refusal = 0;
    st.owner_conn = Some(conn_handle);
    st.total_size = total_size;
    st.received = 0;
    st.expected_sha256 = image_sha256;
    st.sha256 = Sha256::new();
    st.mark = 0;
    st.ota_handle = handle;
    st.update_part = part as usize;
    st.staged_part = 0;
    lock(&WINDOW_BUF).high_water = 0;
    drop(st);
    logi!("ota_ble: BEGIN accepted ({} B)", total_size);
    send_ack(conn_handle, OTA_ACK_BEGIN, ATT_OK, 0);
}

/// Test image only: write `OTA_CTRL` BEGIN for (`total_size`,
/// `image_sha256`) from `conn_handle`, its MAC computed here from the
/// provisioned K_ota over the CURRENT nonce, through the GATT dispatcher
/// (`treddy::dispatch_write` -> `write_ctrl`). Lets a scenario follow a
/// refusal with a valid BEGIN inside the guest, no host round trip between.
/// The MAC and the payload are wiped; neither is printed. `None` when no
/// otatok is provisioned; otherwise the write's ATT status.
#[cfg(feature = "qemu-test")]
pub(crate) fn qemu_write_valid_begin(
    conn_handle: u16,
    total_size: u32,
    image_sha256: &[u8; 32],
) -> Option<u8> {
    use ble_core::treddy::{CHAR_ID_OTA_CTRL, OTA_OP_BEGIN};
    let mut payload = [0u8; 69];
    {
        let st = lock(&OTA_STATE);
        let k_ota = st.k_ota.as_ref()?;
        let mut mac = ota_begin_hmac(k_ota, &st.nonce, total_size, image_sha256);
        payload[0] = OTA_OP_BEGIN;
        payload[1..5].copy_from_slice(&total_size.to_le_bytes());
        payload[5..37].copy_from_slice(image_sha256);
        payload[37..69].copy_from_slice(&mac);
        wipe(&mut mac);
    }
    let att = crate::ble::treddy::dispatch_write(conn_handle, CHAR_ID_OTA_CTRL, &payload);
    wipe(&mut payload);
    Some(att)
}

fn handle_sync_window(conn_handle: u16, offset: u32, win_len: u16, win_crc32: u32) {
    let mut st = lock(&OTA_STATE);
    if st.state != OTA_STATE_RECEIVING || st.owner_conn != Some(conn_handle) {
        let rec = st.received;
        drop(st);
        send_ack(conn_handle, OTA_ACK_SYNC_WINDOW, ATT_ERR_NOT_OWNER, rec);
        return;
    }
    if offset != st.received {
        let rec = st.received;
        drop(st);
        send_ack(conn_handle, OTA_ACK_SYNC_WINDOW, ATT_ERR_BAD_FORMAT, rec);
        return;
    }
    let remaining = st.total_size.saturating_sub(offset);
    let actual_len = if win_len == 0 {
        remaining.min(OTA_WINDOW_SIZE as u32) as usize
    } else {
        win_len as usize
    };
    if actual_len == 0 || actual_len > OTA_WINDOW_SIZE || (actual_len as u32) > remaining {
        let rec = st.received;
        drop(st);
        send_ack(conn_handle, OTA_ACK_SYNC_WINDOW, ATT_ERR_BAD_FORMAT, rec);
        return;
    }

    let mut win = lock(&WINDOW_BUF);
    let slice = &win.data[..actual_len];
    if treddy::crc32_ieee(slice) != win_crc32 {
        let rec = st.received;
        drop(win);
        drop(st);
        send_ack(conn_handle, OTA_ACK_SYNC_WINDOW, ATT_ERR_BAD_FORMAT, rec);
        return;
    }
    if is_busy() {
        abort_handle(&mut st);
        st.refusal = ATT_ERR_BUSY;
        drop(win);
        drop(st);
        logw!("ota_ble: upload aborted — belt/program became active");
        send_ack(conn_handle, OTA_ACK_SYNC_WINDOW, ATT_ERR_BUSY, 0);
        return;
    }

    for &b in slice {
        st.mark = mark_step(st.mark, b);
    }
    st.sha256.update(slice);

    let handle = st.ota_handle;
    // SAFETY: `handle` is open from `esp_ota_begin`; `slice` is live for the
    // synchronous paced flash write.
    let rc = unsafe {
        sys::esp_ota_write(handle, slice.as_ptr() as *const core::ffi::c_void, slice.len())
    };
    win.high_water = 0;
    drop(win);

    if rc != sys::ESP_OK {
        let rec = st.received;
        abort_handle(&mut st);
        st.refusal = ATT_ERR_BAD_FORMAT;
        drop(st);
        logw!("ota_ble: esp_ota_write failed at {} (err {})", rec, rc);
        send_ack(conn_handle, OTA_ACK_SYNC_WINDOW, ATT_ERR_BAD_FORMAT, rec);
        return;
    }
    st.received += actual_len as u32;
    let rec = st.received;
    drop(st);
    send_ack(conn_handle, OTA_ACK_SYNC_WINDOW, ATT_OK, rec);
}

fn handle_commit(conn_handle: u16) {
    let mut st = lock(&OTA_STATE);
    if st.owner_conn != Some(conn_handle) {
        let rec = st.received;
        drop(st);
        send_ack(conn_handle, OTA_ACK_COMMIT, ATT_ERR_NOT_OWNER, rec);
        return;
    }

    let part_ptr: *const sys::esp_partition_t = if st.state == OTA_STATE_RECEIVING {
        if st.received != st.total_size {
            let rec = st.received;
            drop(st);
            send_ack(conn_handle, OTA_ACK_COMMIT, ATT_ERR_BAD_FORMAT, rec);
            return;
        }
        if is_busy() {
            let rec = st.received;
            st.refusal = ATT_ERR_BUSY;
            drop(st);
            send_ack(conn_handle, OTA_ACK_COMMIT, ATT_ERR_BUSY, rec);
            return;
        }
        if usize::from(st.mark) == TEST_MARK.len() && !RUNNING_IS_TEST {
            abort_handle(&mut st);
            st.refusal = ATT_ERR_BAD_FORMAT;
            drop(st);
            logw!("ota_ble: refused QEMU test image");
            send_ack(conn_handle, OTA_ACK_COMMIT, ATT_ERR_BAD_FORMAT, 0);
            return;
        }
        let digest = st.sha256.finalize();
        if !ct_eq32(&digest, &st.expected_sha256) {
            abort_handle(&mut st);
            st.refusal = ATT_ERR_BAD_FORMAT;
            drop(st);
            logw!("ota_ble: full-image SHA-256 mismatch");
            send_ack(conn_handle, OTA_ACK_COMMIT, ATT_ERR_BAD_FORMAT, 0);
            return;
        }

        let handle = st.ota_handle;
        st.ota_handle = 0;
        let part = st.update_part as *const sys::esp_partition_t;
        let total_size = st.total_size;
        // SAFETY: `handle` is the open OTA handle and is consumed by `esp_ota_end`.
        let rc = unsafe { sys::esp_ota_end(handle) };
        if rc != sys::ESP_OK {
            abort_handle(&mut st);
            st.refusal = ATT_ERR_BAD_FORMAT;
            drop(st);
            logw!("ota_ble: esp_ota_end failed (err {})", rc);
            send_ack(conn_handle, OTA_ACK_COMMIT, ATT_ERR_BAD_FORMAT, 0);
            return;
        }
        if image_len(part).is_none_or(|n| n > total_size) {
            abort_handle(&mut st);
            st.refusal = ATT_ERR_BAD_FORMAT;
            drop(st);
            logw!("ota_ble: image extends past uploaded bytes");
            send_ack(conn_handle, OTA_ACK_COMMIT, ATT_ERR_BAD_FORMAT, 0);
            return;
        }
        st.state = OTA_STATE_VERIFYING;
        st.staged_part = part as usize;
        part
    } else if st.state == OTA_STATE_VERIFYING && st.staged_part != 0 {
        st.staged_part as *const sys::esp_partition_t
    } else {
        let rec = st.received;
        drop(st);
        send_ack(conn_handle, OTA_ACK_COMMIT, ATT_ERR_BAD_FORMAT, rec);
        return;
    };

    let blocked = {
        let p = lock(&crate::CTX.program);
        let g = lock(&crate::CTX.guarded);
        restart_blocked(&p, &g)
    };
    if blocked {
        let rec = st.received;
        st.refusal = ATT_ERR_BUSY;
        drop(st);
        send_ack(conn_handle, OTA_ACK_COMMIT, ATT_ERR_BUSY, rec);
        return;
    }

    let rec = st.received;
    st.state = OTA_STATE_COMMITTED;
    st.refusal = 0;
    drop(st);

    send_ack(conn_handle, OTA_ACK_COMMIT, ATT_OK, rec);
    crate::tasks::delay_ms(RESTART_DRAIN_MS);

    // Final atomic check holding `program -> guarded` across boot-slot select
    // and `esp_restart()`, matching `net::ota::restart_into`.
    let p = lock(&crate::CTX.program);
    let g = lock(&crate::CTX.guarded);
    if !restart_blocked(&p, &g) {
        // SAFETY: `part_ptr` is a verified IDF OTA partition descriptor.
        let rc = unsafe { sys::esp_ota_set_boot_partition(part_ptr) };
        if rc == sys::ESP_OK {
            logi!("ota_ble: boot partition selected; restarting");
            // SAFETY: argument-free IDF reset that never returns.
            unsafe { sys::esp_restart() };
        }
        logw!("ota_ble: esp_ota_set_boot_partition failed (err {})", rc);
    } else {
        logw!("ota_ble: restart refused at final check — belt/relay active");
    }
    drop(g);
    drop(p);
    let mut st = lock(&OTA_STATE);
    st.state = OTA_STATE_VERIFYING;
    st.refusal = ATT_ERR_BUSY;
}

fn handle_abort(conn_handle: u16, notify: bool) {
    let mut st = lock(&OTA_STATE);
    abort_handle(&mut st);
    st.refusal = 0;
    drop(st);
    if notify {
        send_ack(conn_handle, OTA_ACK_ABORT, ATT_OK, 0);
    }
}

/// Dedicated `ota_worker` task (core 0, priority 2, WDT-exempt).
pub fn run(_ctx: &'static FirmwareContext) -> ! {
    let (slot, pending) = running_partition_info();
    RUNNING_SLOT_ID.store(slot, Ordering::Relaxed);
    if !pending {
        BOOT_CONFIRMED.store(1, Ordering::Relaxed);
    }
    report_rollback();
    {
        let mut st = lock(&OTA_STATE);
        if !st.key_loaded {
            st.k_ota = load_ota_key();
            st.key_loaded = true;
            fill_random(&mut st.nonce);
            if st.k_ota.is_some() {
                logi!("ota_ble: K_ota derived from otatok");
            } else {
                logw!("ota_ble: no otatok provisioned; BLE OTA will refuse BEGIN");
            }
        }
    }
    logi!("ota_worker task started (prio 2, WDT-exempt)");

    loop {
        if CONFIRM_BOOT_PENDING.swap(false, Ordering::AcqRel) {
            confirm_boot_now();
        }
        let op = {
            let mut st = lock(&OTA_STATE);
            while st.pending.is_none() && !CONFIRM_BOOT_PENDING.load(Ordering::Acquire) {
                st = OTA_WAKE
                    .wait(st)
                    .unwrap_or_else(|poisoned| poisoned.into_inner());
            }
            st.pending.take()
        };
        if let Some(op) = op {
            match op {
                PendingOp::Begin {
                    conn_handle,
                    total_size,
                    image_sha256,
                    hmac,
                } => handle_begin(conn_handle, total_size, image_sha256, hmac),
                PendingOp::SyncWindow {
                    conn_handle,
                    offset,
                    win_len,
                    win_crc32,
                } => handle_sync_window(conn_handle, offset, win_len, win_crc32),
                PendingOp::Commit { conn_handle } => handle_commit(conn_handle),
                PendingOp::Abort {
                    conn_handle,
                    notify,
                } => handle_abort(conn_handle, notify),
            }
        }
    }
}
