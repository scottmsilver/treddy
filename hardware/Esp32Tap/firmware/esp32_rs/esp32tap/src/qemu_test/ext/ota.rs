//! BLE OTA verbs (Task 7b). Test image only.
//!
//! QEMU has no radio, so a BLE OTA reaches the guest the way every other BLE
//! scenario does: through `QT ble_gatt_w` / `QT ble_gatt_r` into
//! `ble::treddy::dispatch_write` / `dispatch_read`, which call the real
//! `ble::ota_ble` handlers. What these verbs add is only what that path cannot
//! carry or show:
//!
//!  * `QT ota_token <64 hex>` provisions the update token the way the USB tool
//!    does (`migrate_partitions.py`): the `otatok` partition, namespace
//!    `esp32tap`, key `ota_token`, a 32-byte blob. The argument is never
//!    echoed. `ota_worker` reads it once at boot, so a scenario reboots after.
//!  * `QT ota_confirm_request` stands in for the one radio event production
//!    confirms a boot on: `ble::on_sync` calls `ota_ble::request_confirm_boot`
//!    once advertising has started. QEMU never advertises, so without this the
//!    test image never confirms an image (that IS the "never confirms" case).
//!    It calls the same function; `confirm_boot_now` and its IDF call run
//!    unchanged on `ota_worker`.
//!  * `QT ota_feed <conn> <src_off> <len> <win_rel> <pkt>` is the bulk data
//!    path. A QT line carries at most ~117 data bytes per OTA_DATA write, so a
//!    ~870 KB image would be ~7400 shim round trips (~14 min sequential). This
//!    reads `len` (<= one 4 KB window) bytes of the `factory` partition at
//!    `src_off` and hands them to `dispatch_write(conn, OTA_DATA, ...)` as
//!    packets of `pkt` bytes (the host tool sends 240) starting at window
//!    offset `win_rel`: the same calls a peer's Write Without Response makes.
//!    The window CRC, the whole-image SHA-256, `esp_ota_write`/`esp_ota_end`
//!    all run unchanged on `ota_worker`, and they check these bytes against
//!    what the host intended. Bytes the host wants that differ from `factory`
//!    go through `QT ble_gatt_w` as ordinary writes. Flash is read with
//!    `esp_partition_read` (SPI1, which stalls the other CPU), never mmap (a
//!    mapping change under QEMU needs the S3 cache freeze it does not model).
//!  * `QT ota_state` reports what IDF itself says (running, boot and next
//!    update slots, each OTA slot's otadata state, the slot the bootloader
//!    last rolled back, the running image's ELF SHA-256): the ground truth
//!    the BLE-visible `OTA_CTRL` read is checked against. Read only.
//!  * [`tap_ack`]: `ble::treddy::notify_ota_ctrl` hands every `OTA_CTRL`
//!    acknowledgement here before NimBLE (which drops it: no peer). It prints
//!    `QTOTAACK conn=<c> hex=<6 B> nonce=<16 B>`, which is how a scenario
//!    receives the notification the host tool waits on (and the nonce the
//!    handler left, so a refusal can be answered with no read between).
//!  * [`tap_auth`]: `ota_ble::handle_begin` reports which branch decided
//!    each BEGIN, with the guest clock it decided with and the lockout
//!    deadline (`QTOTAAUTH conn=<c> t_us=<now> until=<us> verdict=<v>`).
//!  * `QT ota_lockout_seq` runs a lockout sequence inside the guest, through
//!    the real dispatcher, with no host round trip between its writes.

use crate::qt;
use core::ffi::CStr;
use core::sync::atomic::{AtomicU32, Ordering};
use esp_idf_sys as sys;

const TOKEN_PART: &CStr = c"otatok";
const TOKEN_NS: &CStr = c"esp32tap";
const TOKEN_KEY: &CStr = c"ota_token";
const TOKEN_BYTES: usize = 32;

pub fn dispatch(verb: &str, args: &str) -> bool {
    match verb {
        "ota_token" => ota_token(args),
        "ota_confirm_request" => {
            crate::ble::ota_ble::request_confirm_boot();
            qt!("QTOK ota_confirm_request queued=1");
        }
        "ota_state" => ota_state(),
        "ota_feed" => ota_feed(args),
        "ota_lockout_seq" => ota_lockout_seq(args),
        _ => return false,
    }
    true
}

/// `QTOTAAUTH conn=<c> t_us=<now> until=<lockout_until> verdict=<v>`: which
/// branch of `handle_begin`'s authentication decided a BEGIN (`lockout`,
/// `no_token`, `bad_mac`, or `authenticated`, after which the belt checks
/// still apply), the guest clock it decided with, and the lockout deadline
/// as that branch left it. Observation only.
pub fn tap_auth(conn_handle: u16, now_us: i64, lockout_until_us: i64, verdict: &str) {
    qt!(
        "QTOTAAUTH conn={} t_us={} until={} verdict={}",
        conn_handle,
        now_us,
        lockout_until_us,
        verdict
    );
}

/// `QTOTAACK conn=<c> hex=<ack> nonce=<16 B>` for one `OTA_CTRL`
/// notification, with the challenge nonce as the handler left it (every
/// `send_ack` runs after `OTA_STATE` is released). The nonce is public (the
/// `OTA_CTRL` read returns it to any peer); carrying it on the ack lets a
/// scenario answer a refusal with no read in between.
pub fn tap_ack(conn_handle: u16, data: &[u8]) {
    let mut hex = [0u8; 32];
    let mut nonce_hex = [0u8; 32];
    let nonce = crate::ble::ota_ble::current_nonce();
    qt!(
        "QTOTAACK conn={} hex={} nonce={}",
        conn_handle,
        hex_of(data, &mut hex),
        hex_of(&nonce, &mut nonce_hex)
    );
    ACKS.fetch_add(1, Ordering::AcqRel);
}

/// Every `OTA_CTRL` acknowledgement so far: how `ota_lockout_seq` knows
/// `ota_worker` has decided one request before it writes the next.
static ACKS: AtomicU32 = AtomicU32::new(0);
/// How long `ota_lockout_seq` waits for one acknowledgement.
const SEQ_ACK_WAIT_MS: u32 = 2_000;
/// `ota_lockout_seq`'s report for a step it never reached.
const SEQ_NOT_RUN: u8 = 0xFF;

/// One `OTA_CTRL` write of the in-guest sequence, then the wait for
/// `ota_worker`'s acknowledgement. `Some(att)`: the write's ATT status (a
/// refused write has no acknowledgement to wait for). `None`: no
/// acknowledgement arrived in time.
fn seq_step(write: impl FnOnce() -> u8) -> Option<u8> {
    let before = ACKS.load(Ordering::Acquire);
    let att = write();
    if att != 0 {
        return Some(att);
    }
    for _ in 0..SEQ_ACK_WAIT_MS {
        if ACKS.load(Ordering::Acquire) != before {
            return Some(att);
        }
        crate::tasks::delay_ms(1);
    }
    None
}

/// `QT ota_lockout_seq <conn> <abort_conn|-> <total_size> <sha256 hex>
/// <bad mac hex>` -> `QTOK ota_lockout_seq atts=<a>,<b>,<c>,<d>`.
///
/// Inside the guest, back to back, each through the GATT dispatcher
/// (`treddy::dispatch_write` -> `ota_ble::write_ctrl`) and each only after
/// `ota_worker` acknowledged the one before: (a) BEGIN with `bad mac` from
/// `conn`, (b) the same again, (c) ABORT from `abort_conn` unless `-`,
/// (d) BEGIN from `conn` whose MAC is right for the nonce at that moment,
/// made from the provisioned K_ota (`ota_ble::qemu_write_valid_begin`, which
/// never prints it). So a lockout scenario does not race the host clock.
/// The ATT status of each write is reported (255: not reached); what each
/// BEGIN was decided by is in its `QTOTAAUTH` line. Touches no motion path.
#[inline(never)]
fn ota_lockout_seq(args: &str) {
    use ble_core::treddy::{CHAR_ID_OTA_CTRL, OTA_OP_ABORT, OTA_OP_BEGIN};

    let mut it = args.split_whitespace();
    let conn = it.next().and_then(|s| s.parse::<u16>().ok());
    let abort_conn = match it.next() {
        Some("-") => Some(None),
        Some(s) => s.parse::<u16>().ok().map(Some),
        None => None,
    };
    let size = it.next().and_then(|s| s.parse::<u32>().ok());
    let mut sha = [0u8; 32];
    let mut bad = [0u8; 32];
    let sha_ok = it.next().is_some_and(|s| unhex(s, &mut sha));
    let bad_ok = it.next().is_some_and(|s| unhex(s, &mut bad));
    let (Some(conn), Some(abort_conn), Some(size), true, true, None) =
        (conn, abort_conn, size, sha_ok, bad_ok, it.next())
    else {
        qt!("QTERR ota_lockout_seq_args");
        return;
    };
    let mut begin = [0u8; 69];
    begin[0] = OTA_OP_BEGIN;
    begin[1..5].copy_from_slice(&size.to_le_bytes());
    begin[5..37].copy_from_slice(&sha);
    begin[37..69].copy_from_slice(&bad);

    let mut atts = [SEQ_NOT_RUN; 4];
    'seq: {
        for slot in atts.iter_mut().take(2) {
            match seq_step(|| crate::ble::treddy::dispatch_write(conn, CHAR_ID_OTA_CTRL, &begin)) {
                Some(att) => *slot = att,
                None => break 'seq,
            }
        }
        if let Some(other) = abort_conn {
            match seq_step(|| {
                crate::ble::treddy::dispatch_write(other, CHAR_ID_OTA_CTRL, &[OTA_OP_ABORT])
            }) {
                Some(att) => atts[2] = att,
                None => break 'seq,
            }
        }
        let mut no_key = false;
        let got = seq_step(|| {
            crate::ble::ota_ble::qemu_write_valid_begin(conn, size, &sha).unwrap_or_else(|| {
                no_key = true;
                SEQ_NOT_RUN
            })
        });
        if no_key {
            qt!("QTERR ota_lockout_seq no_otatok");
            return;
        }
        if let Some(att) = got {
            atts[3] = att;
        }
    }
    qt!(
        "QTOK ota_lockout_seq atts={},{},{},{}",
        atts[0],
        atts[1],
        atts[2],
        atts[3]
    );
}

fn hex_of<'a>(raw: &[u8], out: &'a mut [u8]) -> &'a str {
    const HEX: &[u8; 16] = b"0123456789abcdef";
    let n = raw.len().min(out.len() / 2);
    for (i, b) in raw[..n].iter().enumerate() {
        out[2 * i] = HEX[usize::from(b >> 4)];
        out[2 * i + 1] = HEX[usize::from(b & 0x0F)];
    }
    core::str::from_utf8(&out[..2 * n]).unwrap_or("?")
}

fn unhex(text: &str, out: &mut [u8]) -> bool {
    let t = text.as_bytes();
    if t.len() != out.len() * 2 {
        return false;
    }
    for (i, o) in out.iter_mut().enumerate() {
        let Ok(s) = core::str::from_utf8(&t[2 * i..2 * i + 2]) else {
            return false;
        };
        let Ok(v) = u8::from_str_radix(s, 16) else {
            return false;
        };
        *o = v;
    }
    true
}

#[inline(never)]
fn ota_token(args: &str) {
    let mut raw = [0u8; TOKEN_BYTES];
    if !unhex(args.trim(), &mut raw) {
        qt!("QTERR ota_token_args");
        return;
    }
    // SAFETY: `TOKEN_PART` is a `'static` NUL-terminated label.
    let rc = unsafe { sys::nvs_flash_init_partition(TOKEN_PART.as_ptr()) };
    let mut ok = rc == sys::ESP_OK;
    if ok {
        let mut h: sys::nvs_handle_t = 0;
        // SAFETY: partition and namespace are `'static` literals; `h` is
        // written on success and closed below.
        let open = unsafe {
            sys::nvs_open_from_partition(
                TOKEN_PART.as_ptr(),
                TOKEN_NS.as_ptr(),
                sys::nvs_open_mode_t_NVS_READWRITE,
                &mut h,
            )
        };
        ok = open == sys::ESP_OK
            && crate::hal::nvs::write(h, TOKEN_KEY, &raw) == sys::ESP_OK
            && crate::hal::nvs::commit(h) == sys::ESP_OK;
        if open == sys::ESP_OK {
            crate::hal::nvs::close(h);
        }
        // SAFETY: `TOKEN_PART` is a `'static` label; no handle remains open.
        unsafe { sys::nvs_flash_deinit_partition(TOKEN_PART.as_ptr()) };
    }
    for b in raw.iter_mut() {
        // SAFETY: `b` is a live exclusive reference into `raw`; the volatile
        // store keeps the compiler from eliding the wipe of the token.
        unsafe { core::ptr::write_volatile(b, 0) };
    }
    if ok {
        qt!("QTOK ota_token ok=1");
    } else {
        qt!("QTERR ota_token rc={}", rc);
    }
}

fn find_app(subtype: sys::esp_partition_subtype_t) -> *const sys::esp_partition_t {
    // SAFETY: a lookup in IDF's static partition table; a null label matches
    // any. The result is null or a `'static` descriptor.
    unsafe {
        sys::esp_partition_find_first(
            sys::esp_partition_type_t_ESP_PARTITION_TYPE_APP,
            subtype,
            core::ptr::null(),
        )
    }
}

fn label(p: *const sys::esp_partition_t) -> &'static str {
    if p.is_null() {
        return "none";
    }
    // SAFETY: `p` is non-null, so a `'static` entry of IDF's partition table,
    // whose `label` is a NUL-terminated array inside it.
    let c = unsafe { CStr::from_ptr((*p).label.as_ptr()) };
    c.to_str().unwrap_or("?")
}

fn state_name(p: *const sys::esp_partition_t) -> &'static str {
    if p.is_null() {
        return "absent";
    }
    let mut st: sys::esp_ota_img_states_t = 0;
    // SAFETY: `p` is a live partition descriptor; `st` is a live local.
    let rc = unsafe { sys::esp_ota_get_state_partition(p, &mut st) };
    if rc != sys::ESP_OK {
        return "none";
    }
    match st {
        sys::esp_ota_img_states_t_ESP_OTA_IMG_NEW => "new",
        sys::esp_ota_img_states_t_ESP_OTA_IMG_PENDING_VERIFY => "pending_verify",
        sys::esp_ota_img_states_t_ESP_OTA_IMG_VALID => "valid",
        sys::esp_ota_img_states_t_ESP_OTA_IMG_INVALID => "invalid",
        sys::esp_ota_img_states_t_ESP_OTA_IMG_ABORTED => "aborted",
        _ => "undefined",
    }
}

/// `QT ota_state` -> `QTOK ota_state running=<label> boot=<label>
/// next=<label> ota0=<state> ota1=<state> invalid=<label|none>
/// build=<64 hex>`.
#[inline(never)]
fn ota_state() {
    // SAFETY: argument-free / null-argument IDF lookups returning null or a
    // `'static` partition descriptor, and the running image's `'static`
    // application descriptor.
    let (running, boot, next, invalid, desc) = unsafe {
        (
            sys::esp_ota_get_running_partition(),
            sys::esp_ota_get_boot_partition(),
            sys::esp_ota_get_next_update_partition(core::ptr::null()),
            sys::esp_ota_get_last_invalid_partition(),
            &*sys::esp_app_get_description(),
        )
    };
    let ota0 = find_app(sys::esp_partition_subtype_t_ESP_PARTITION_SUBTYPE_APP_OTA_0);
    let ota1 = find_app(sys::esp_partition_subtype_t_ESP_PARTITION_SUBTYPE_APP_OTA_1);
    let mut build = [0u8; 64];
    qt!(
        "QTOK ota_state running={} boot={} next={} ota0={} ota1={} invalid={} build={}",
        label(running),
        label(boot),
        label(next),
        state_name(ota0),
        state_name(ota1),
        label(invalid),
        hex_of(&desc.app_elf_sha256, &mut build)
    );
}

/// `QT ota_feed <conn> <src_off> <len> <win_rel> <pkt>` -> `QTOK ota_feed
/// packets=<n> fed=<bytes> status=<ATT>`. Stops at the first packet the
/// handler refuses and reports its status.
#[inline(never)]
fn ota_feed(args: &str) {
    use ble_core::treddy::{CHAR_ID_OTA_DATA, OTA_MAX_DATA_PAYLOAD, OTA_WINDOW_SIZE};

    let mut it = args.split_whitespace();
    let parsed = (
        it.next().and_then(|s| s.parse::<u16>().ok()),
        it.next().and_then(|s| s.parse::<u32>().ok()),
        it.next().and_then(|s| s.parse::<usize>().ok()),
        it.next().and_then(|s| s.parse::<usize>().ok()),
        it.next().and_then(|s| s.parse::<usize>().ok()),
        it.next(),
    );
    let (Some(conn), Some(src_off), Some(len), Some(rel), Some(pkt), None) = parsed else {
        qt!("QTERR ota_feed_args");
        return;
    };
    if len == 0
        || pkt == 0
        || pkt > OTA_MAX_DATA_PAYLOAD
        || rel.saturating_add(len) > OTA_WINDOW_SIZE
    {
        qt!("QTERR ota_feed_args");
        return;
    }
    let part = find_app(sys::esp_partition_subtype_t_ESP_PARTITION_SUBTYPE_APP_FACTORY);
    // SAFETY: `part` is checked non-null first; then a `'static` descriptor.
    if part.is_null() || (src_off as usize).saturating_add(len) > unsafe { (*part).size } as usize {
        qt!("QTERR ota_feed_range");
        return;
    }
    let mut buf = [0u8; 2 + OTA_MAX_DATA_PAYLOAD];
    let (mut done, mut packets, mut status) = (0usize, 0u32, 0u8);
    while done < len {
        let k = pkt.min(len - done);
        // SAFETY: `part` is a live descriptor and the range was checked
        // against its size; `buf[2..2 + k]` is live, exclusive and `k` bytes.
        let rc = unsafe {
            sys::esp_partition_read(
                part,
                src_off as usize + done,
                buf[2..].as_mut_ptr() as *mut core::ffi::c_void,
                k,
            )
        };
        if rc != sys::ESP_OK {
            qt!("QTERR ota_feed_read rc={} at={}", rc, done);
            return;
        }
        buf[..2].copy_from_slice(&((rel + done) as u16).to_le_bytes());
        status = crate::ble::treddy::dispatch_write(conn, CHAR_ID_OTA_DATA, &buf[..2 + k]);
        packets += 1;
        if status != 0 {
            break;
        }
        done += k;
    }
    qt!("QTOK ota_feed packets={} fed={} status={}", packets, done, status);
}
