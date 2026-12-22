//! `TRDY-GATT v1` wire codec, canonical program staging, and pure-Rust crypto
//! primitives (`CRC-32`, `CRC-16-CCITT`, `SHA-256`, `HMAC-SHA256`).
//!
//! All multi-byte integers on the wire are **little-endian**.
//!
//! Structural guarantees:
//! - `#![no_std]` outside `cfg(test)` with zero heap allocation on every encode,
//!   decode, hash, and staging path.
//! - Zero external crates.
//! - Total, non-panicking parsers over arbitrary untrusted byte slices.

// --- UUIDs & Characteristic IDs ---------------------------------------------

/// Custom Treddy GATT Service UUID (`74726564-6479-4001-8000-00805f9b34fb`).
pub const SERVICE_SHORT: u16 = 0x4001;
/// `CMD_STOP_PAUSE` characteristic (`char_id = 1`, `...4002-...`).
pub const CHAR_CMD_STOP_PAUSE_SHORT: u16 = 0x4002;
/// `CMD_CONTROL` characteristic (`char_id = 2`, `...4003-...`).
pub const CHAR_CMD_CONTROL_SHORT: u16 = 0x4003;
/// `STATE_NOTIFY` characteristic (`char_id = 3`, `...4004-...`).
pub const CHAR_STATE_NOTIFY_SHORT: u16 = 0x4004;
/// `BULK_STREAM` characteristic (`char_id = 4`, `...4005-...`).
pub const CHAR_BULK_STREAM_SHORT: u16 = 0x4005;
/// `OTA_CTRL` characteristic (`char_id = 5`, `...4006-...`).
pub const CHAR_OTA_CTRL_SHORT: u16 = 0x4006;
/// `OTA_DATA` characteristic (`char_id = 6`, `...4007-...`).
pub const CHAR_OTA_DATA_SHORT: u16 = 0x4007;

/// Compact characteristic IDs shared with `TRDY-BRIDGE v1` and firmware dispatch.
pub const CHAR_ID_CMD_STOP_PAUSE: u8 = 1;
pub const CHAR_ID_CMD_CONTROL: u8 = 2;
pub const CHAR_ID_STATE_NOTIFY: u8 = 3;
pub const CHAR_ID_BULK_STREAM: u8 = 4;
pub const CHAR_ID_OTA_CTRL: u8 = 5;
pub const CHAR_ID_OTA_DATA: u8 = 6;

/// Expand a 16-bit Treddy characteristic/service ID (`0x4001..=0x4007`) into
/// standard RFC 4122 big-endian 128-bit UUID bytes:
/// `74726564-6479-XXXX-8000-00805f9b34fb` (`"treddy"` prefix).
pub const fn treddy_uuid128_be(short: u16) -> [u8; 16] {
    [
        0x74,
        0x72,
        0x65,
        0x64,
        0x64,
        0x79,
        (short >> 8) as u8,
        (short & 0xFF) as u8,
        0x80,
        0x00,
        0x00,
        0x80,
        0x5F,
        0x9B,
        0x34,
        0xFB,
    ]
}

/// Expand a 16-bit Treddy characteristic/service ID into NimBLE little-endian
/// 128-bit UUID byte order (the exact byte-reversal of [`treddy_uuid128_be`]).
pub const fn treddy_uuid128_le(short: u16) -> [u8; 16] {
    let be = treddy_uuid128_be(short);
    [
        be[15], be[14], be[13], be[12], be[11], be[10], be[9], be[8], be[7], be[6], be[5], be[4],
        be[3], be[2], be[1], be[0],
    ]
}

pub const SERVICE_UUID_BE: [u8; 16] = treddy_uuid128_be(SERVICE_SHORT);
pub const SERVICE_UUID_LE: [u8; 16] = treddy_uuid128_le(SERVICE_SHORT);

pub const CHAR_CMD_STOP_PAUSE_UUID_BE: [u8; 16] = treddy_uuid128_be(CHAR_CMD_STOP_PAUSE_SHORT);
pub const CHAR_CMD_STOP_PAUSE_UUID_LE: [u8; 16] = treddy_uuid128_le(CHAR_CMD_STOP_PAUSE_SHORT);

pub const CHAR_CMD_CONTROL_UUID_BE: [u8; 16] = treddy_uuid128_be(CHAR_CMD_CONTROL_SHORT);
pub const CHAR_CMD_CONTROL_UUID_LE: [u8; 16] = treddy_uuid128_le(CHAR_CMD_CONTROL_SHORT);

pub const CHAR_STATE_NOTIFY_UUID_BE: [u8; 16] = treddy_uuid128_be(CHAR_STATE_NOTIFY_SHORT);
pub const CHAR_STATE_NOTIFY_UUID_LE: [u8; 16] = treddy_uuid128_le(CHAR_STATE_NOTIFY_SHORT);

pub const CHAR_BULK_STREAM_UUID_BE: [u8; 16] = treddy_uuid128_be(CHAR_BULK_STREAM_SHORT);
pub const CHAR_BULK_STREAM_UUID_LE: [u8; 16] = treddy_uuid128_le(CHAR_BULK_STREAM_SHORT);

pub const CHAR_OTA_CTRL_UUID_BE: [u8; 16] = treddy_uuid128_be(CHAR_OTA_CTRL_SHORT);
pub const CHAR_OTA_CTRL_UUID_LE: [u8; 16] = treddy_uuid128_le(CHAR_OTA_CTRL_SHORT);

pub const CHAR_OTA_DATA_UUID_BE: [u8; 16] = treddy_uuid128_be(CHAR_OTA_DATA_SHORT);
pub const CHAR_OTA_DATA_UUID_LE: [u8; 16] = treddy_uuid128_le(CHAR_OTA_DATA_SHORT);

pub const SERVICE_UUID_STR: &str = "74726564-6479-4001-8000-00805f9b34fb";
pub const CHAR_CMD_STOP_PAUSE_UUID_STR: &str = "74726564-6479-4002-8000-00805f9b34fb";
pub const CHAR_CMD_CONTROL_UUID_STR: &str = "74726564-6479-4003-8000-00805f9b34fb";
pub const CHAR_STATE_NOTIFY_UUID_STR: &str = "74726564-6479-4004-8000-00805f9b34fb";
pub const CHAR_BULK_STREAM_UUID_STR: &str = "74726564-6479-4005-8000-00805f9b34fb";
pub const CHAR_OTA_CTRL_UUID_STR: &str = "74726564-6479-4006-8000-00805f9b34fb";
pub const CHAR_OTA_DATA_UUID_STR: &str = "74726564-6479-4007-8000-00805f9b34fb";

/// Map a `char_id` (`1..=6`) to its NimBLE little-endian 128-bit UUID.
pub const fn char_id_to_uuid_le(char_id: u8) -> Option<[u8; 16]> {
    match char_id {
        CHAR_ID_CMD_STOP_PAUSE => Some(CHAR_CMD_STOP_PAUSE_UUID_LE),
        CHAR_ID_CMD_CONTROL => Some(CHAR_CMD_CONTROL_UUID_LE),
        CHAR_ID_STATE_NOTIFY => Some(CHAR_STATE_NOTIFY_UUID_LE),
        CHAR_ID_BULK_STREAM => Some(CHAR_BULK_STREAM_UUID_LE),
        CHAR_ID_OTA_CTRL => Some(CHAR_OTA_CTRL_UUID_LE),
        CHAR_ID_OTA_DATA => Some(CHAR_OTA_DATA_UUID_LE),
        _ => None,
    }
}

// --- ATT Application Error Constants (0x00, 0x80..=0x8B) --------------------

pub const ATT_OK: u8 = 0x00;
pub const ATT_ERR_BAD_FORMAT: u8 = 0x80;
pub const ATT_ERR_NOT_OWNER: u8 = 0x81;
pub const ATT_ERR_INHIBITED: u8 = 0x82;
pub const ATT_ERR_REFUSED: u8 = 0x83;
pub const ATT_ERR_EXITING: u8 = 0x84;
pub const ATT_ERR_GEN_EXHAUSTED: u8 = 0x85;
pub const ATT_ERR_PROXY_ONLY: u8 = 0x86;
pub const ATT_ERR_CONSOLE_HAS_BELT: u8 = 0x87;
pub const ATT_ERR_AUTH_REQUIRED: u8 = 0x88;
pub const ATT_ERR_BUSY: u8 = 0x89;
pub const ATT_ERR_NO_PAUSED_PROG: u8 = 0x8A;
pub const ATT_ERR_FAULT_LATCHED: u8 = 0x8B;

// --- CRC-32 (IEEE 802.3, poly 0xEDB88320) -----------------------------------

/// Streaming IEEE 802.3 CRC-32 (reflected polynomial `0xEDB88320`).
#[derive(Clone, Copy, Debug)]
pub struct Crc32 {
    state: u32,
}

impl Crc32 {
    pub const fn new() -> Self {
        Self { state: 0xFFFF_FFFF }
    }

    #[inline]
    pub fn update_byte(&mut self, byte: u8) {
        let mut crc = self.state ^ (byte as u32);
        let mut i = 0;
        while i < 8 {
            let mask = (crc & 1).wrapping_neg();
            crc = (crc >> 1) ^ (0xEDB8_8320 & mask);
            i += 1;
        }
        self.state = crc;
    }

    pub fn update(&mut self, data: &[u8]) {
        for &b in data {
            self.update_byte(b);
        }
    }

    pub const fn finalize(self) -> u32 {
        !self.state
    }
}

impl Default for Crc32 {
    fn default() -> Self {
        Self::new()
    }
}

/// One-shot IEEE 802.3 CRC-32.
pub fn crc32_ieee(data: &[u8]) -> u32 {
    let mut c = Crc32::new();
    c.update(data);
    c.finalize()
}

// --- CRC-16-CCITT-FALSE (poly 0x1021, init 0xFFFF) --------------------------

/// Streaming CRC-16-CCITT-FALSE (`poly = 0x1021`, `init = 0xFFFF`, no final XOR).
#[derive(Clone, Copy, Debug)]
pub struct Crc16 {
    state: u16,
}

impl Crc16 {
    pub const fn new() -> Self {
        Self { state: 0xFFFF }
    }

    #[inline]
    pub fn update_byte(&mut self, byte: u8) {
        let mut crc = self.state ^ ((byte as u16) << 8);
        let mut i = 0;
        while i < 8 {
            if (crc & 0x8000) != 0 {
                crc = (crc << 1) ^ 0x1021;
            } else {
                crc <<= 1;
            }
            i += 1;
        }
        self.state = crc;
    }

    pub fn update(&mut self, data: &[u8]) {
        for &b in data {
            self.update_byte(b);
        }
    }

    pub const fn finalize_raw(self) -> u16 {
        self.state
    }

    /// Finalize CRC-16, remapping `0` to `1` so `0` unambiguously means "no program".
    pub const fn finalize_nonzero(self) -> u16 {
        if self.state == 0 {
            1
        } else {
            self.state
        }
    }
}

impl Default for Crc16 {
    fn default() -> Self {
        Self::new()
    }
}

/// One-shot raw CRC-16-CCITT-FALSE.
pub fn crc16_ccitt(data: &[u8]) -> u16 {
    let mut c = Crc16::new();
    c.update(data);
    c.finalize_raw()
}

/// One-shot CRC-16-CCITT-FALSE guaranteed non-zero (`0` is remapped to `1`).
pub fn crc16_ccitt_nonzero(data: &[u8]) -> u16 {
    let mut c = Crc16::new();
    c.update(data);
    c.finalize_nonzero()
}

// --- SHA-256 (FIPS 180-4) & HMAC-SHA256 (RFC 2104) --------------------------

const SHA256_IV: [u32; 8] = [
    0x6a09_e667,
    0xbb67_ae85,
    0x3c6e_f372,
    0xa54f_f53a,
    0x510e_527f,
    0x9b05_688c,
    0x1f83_d9ab,
    0x5be0_cd19,
];

const SHA256_K: [u32; 64] = [
    0x428a_2f98, 0x7137_4491, 0xb5c0_fbcf, 0xe9b5_dba5, 0x3956_c25b, 0x59f1_11f1, 0x923f_82a4,
    0xab1c_5ed5, 0xd807_aa98, 0x1283_5b01, 0x2431_85be, 0x550c_7dc3, 0x72be_5d74, 0x80de_b1fe,
    0x9bdc_06a7, 0xc19b_f174, 0xe49b_69c1, 0xefbe_4786, 0x0fc1_9dc6, 0x240c_a1cc, 0x2de9_2c6f,
    0x4a74_84aa, 0x5cb0_a9dc, 0x76f9_88da, 0x983e_5152, 0xa831_c66d, 0xb003_27c8, 0xbf59_7fc7,
    0xc6e0_0bf3, 0xd5a7_9147, 0x06ca_6351, 0x1429_2967, 0x27b7_0a85, 0x2e1b_2138, 0x4d2c_6dfc,
    0x5338_0d13, 0x650a_7354, 0x766a_0abb, 0x81c2_c92e, 0x9272_2c85, 0xa2bf_e8a1, 0xa81a_664b,
    0xc24b_8b70, 0xc76c_51a3, 0xd192_e819, 0xd699_0624, 0xf40e_3585, 0x106a_a070, 0x19a4_c116,
    0x1e37_6c08, 0x2748_774c, 0x34b0_bcb5, 0x391c_0cb3, 0x4ed8_aa4a, 0x5b9c_ca4f, 0x682e_6ff3,
    0x748f_82ee, 0x78a5_636f, 0x84c8_7814, 0x8cc7_0208, 0x90be_fffa, 0xa450_6ceb, 0xbef9_a3f7,
    0xc671_78f2,
];

/// Streaming FIPS 180-4 SHA-256 hasher (zero heap allocation).
#[derive(Clone, Copy, Debug)]
pub struct Sha256 {
    h: [u32; 8],
    buf: [u8; 64],
    buf_len: usize,
    total_len: u64,
}

impl Sha256 {
    pub const fn new() -> Self {
        Self {
            h: SHA256_IV,
            buf: [0u8; 64],
            buf_len: 0,
            total_len: 0,
        }
    }

    pub fn update(&mut self, mut data: &[u8]) {
        self.total_len = self.total_len.wrapping_add(data.len() as u64);

        if self.buf_len > 0 {
            let need = 64 - self.buf_len;
            if data.len() < need {
                self.buf[self.buf_len..self.buf_len + data.len()].copy_from_slice(data);
                self.buf_len += data.len();
                return;
            }
            self.buf[self.buf_len..64].copy_from_slice(&data[..need]);
            let block = self.buf;
            self.compress(&block);
            self.buf_len = 0;
            data = &data[need..];
        }

        while data.len() >= 64 {
            let mut block = [0u8; 64];
            block.copy_from_slice(&data[..64]);
            self.compress(&block);
            data = &data[64..];
        }

        if !data.is_empty() {
            self.buf[..data.len()].copy_from_slice(data);
            self.buf_len = data.len();
        }
    }

    pub fn finalize(mut self) -> [u8; 32] {
        let bit_len = self.total_len.wrapping_mul(8);
        self.buf[self.buf_len] = 0x80;
        self.buf_len += 1;

        if self.buf_len > 56 {
            for b in &mut self.buf[self.buf_len..64] {
                *b = 0;
            }
            let block = self.buf;
            self.compress(&block);
            self.buf_len = 0;
        }

        for b in &mut self.buf[self.buf_len..56] {
            *b = 0;
        }
        self.buf[56..64].copy_from_slice(&bit_len.to_be_bytes());
        let block = self.buf;
        self.compress(&block);

        let mut out = [0u8; 32];
        for (i, &word) in self.h.iter().enumerate() {
            out[i * 4..i * 4 + 4].copy_from_slice(&word.to_be_bytes());
        }
        out
    }

    fn compress(&mut self, block: &[u8; 64]) {
        let mut w = [0u32; 64];
        for i in 0..16 {
            w[i] = u32::from_be_bytes([
                block[i * 4],
                block[i * 4 + 1],
                block[i * 4 + 2],
                block[i * 4 + 3],
            ]);
        }
        for i in 16..64 {
            let s0 = w[i - 15].rotate_right(7) ^ w[i - 15].rotate_right(18) ^ (w[i - 15] >> 3);
            let s1 = w[i - 2].rotate_right(17) ^ w[i - 2].rotate_right(19) ^ (w[i - 2] >> 10);
            w[i] = w[i - 16]
                .wrapping_add(s0)
                .wrapping_add(w[i - 7])
                .wrapping_add(s1);
        }

        let [mut a, mut b, mut c, mut d, mut e, mut f, mut g, mut h] = self.h;

        for i in 0..64 {
            let s1 = e.rotate_right(6) ^ e.rotate_right(11) ^ e.rotate_right(25);
            let ch = (e & f) ^ ((!e) & g);
            let temp1 = h
                .wrapping_add(s1)
                .wrapping_add(ch)
                .wrapping_add(SHA256_K[i])
                .wrapping_add(w[i]);
            let s0 = a.rotate_right(2) ^ a.rotate_right(13) ^ a.rotate_right(22);
            let maj = (a & b) ^ (a & c) ^ (b & c);
            let temp2 = s0.wrapping_add(maj);

            h = g;
            g = f;
            f = e;
            e = d.wrapping_add(temp1);
            d = c;
            c = b;
            b = a;
            a = temp1.wrapping_add(temp2);
        }

        self.h[0] = self.h[0].wrapping_add(a);
        self.h[1] = self.h[1].wrapping_add(b);
        self.h[2] = self.h[2].wrapping_add(c);
        self.h[3] = self.h[3].wrapping_add(d);
        self.h[4] = self.h[4].wrapping_add(e);
        self.h[5] = self.h[5].wrapping_add(f);
        self.h[6] = self.h[6].wrapping_add(g);
        self.h[7] = self.h[7].wrapping_add(h);
    }
}

impl Default for Sha256 {
    fn default() -> Self {
        Self::new()
    }
}

/// One-shot SHA-256.
pub fn sha256(data: &[u8]) -> [u8; 32] {
    let mut h = Sha256::new();
    h.update(data);
    h.finalize()
}

/// Streaming HMAC-SHA256 (RFC 2104, zero heap allocation).
#[derive(Clone, Copy, Debug)]
pub struct HmacSha256 {
    inner: Sha256,
    outer_key: [u8; 64],
}

impl HmacSha256 {
    pub fn new(key: &[u8]) -> Self {
        let mut key_block = [0u8; 64];
        if key.len() > 64 {
            let hashed = sha256(key);
            key_block[..32].copy_from_slice(&hashed);
        } else {
            key_block[..key.len()].copy_from_slice(key);
        }

        let mut inner_key = [0u8; 64];
        let mut outer_key = [0u8; 64];
        for i in 0..64 {
            inner_key[i] = key_block[i] ^ 0x36;
            outer_key[i] = key_block[i] ^ 0x5C;
        }

        let mut inner = Sha256::new();
        inner.update(&inner_key);
        Self { inner, outer_key }
    }

    pub fn update(&mut self, data: &[u8]) {
        self.inner.update(data);
    }

    pub fn finalize(self) -> [u8; 32] {
        let inner_hash = self.inner.finalize();
        let mut outer = Sha256::new();
        outer.update(&self.outer_key);
        outer.update(&inner_hash);
        outer.finalize()
    }
}

/// One-shot HMAC-SHA256.
pub fn hmac_sha256(key: &[u8], msg: &[u8]) -> [u8; 32] {
    let mut mac = HmacSha256::new(key);
    mac.update(msg);
    mac.finalize()
}

/// Constant-time 32-byte equality check.
pub fn ct_eq32(a: &[u8; 32], b: &[u8; 32]) -> bool {
    let mut diff: u8 = 0;
    let mut i = 0;
    while i < 32 {
        diff |= a[i] ^ b[i];
        i += 1;
    }
    core::hint::black_box(diff) == 0
}

// --- Treddy Key Derivation & Authentication HMACs ---------------------------

pub const OTA_KEY_DOMAIN: &[u8] = b"treddy-ble-ota-v1";
pub const CTRL_AUTH_DOMAIN: &[u8] = b"treddy-ctrl-v1";

/// `K_ota = SHA256(b"treddy-ble-ota-v1" || raw_token)`.
pub fn derive_ota_key(raw_token: &[u8; 32]) -> [u8; 32] {
    let mut h = Sha256::new();
    h.update(OTA_KEY_DOMAIN);
    h.update(raw_token);
    h.finalize()
}

/// `HMAC_SHA256(k_ota, nonce || total_size.to_le_bytes() || image_sha256)`.
pub fn ota_begin_hmac(
    k_ota: &[u8; 32],
    nonce: &[u8; 16],
    total_size: u32,
    image_sha256: &[u8; 32],
) -> [u8; 32] {
    let mut mac = HmacSha256::new(k_ota);
    mac.update(nonce);
    mac.update(&total_size.to_le_bytes());
    mac.update(image_sha256);
    mac.finalize()
}

/// `HMAC_SHA256(k_ctrl, nonce || b"treddy-ctrl-v1")`.
pub fn ctrl_auth_hmac(k_ctrl: &[u8; 32], nonce: &[u8; 16]) -> [u8; 32] {
    let mut mac = HmacSha256::new(k_ctrl);
    mac.update(nonce);
    mac.update(CTRL_AUTH_DOMAIN);
    mac.finalize()
}

// --- CMD_STOP_PAUSE (char_id = 1) -------------------------------------------

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
#[repr(u8)]
pub enum StopPauseOp {
    Stop = 0x01,
    EmergencyStop = 0x02,
    Pause = 0x03,
    Resume = 0x04,
    ProxyHandback = 0x05,
    ResetFault = 0x06,
}

impl StopPauseOp {
    pub const fn from_u8(v: u8) -> Option<Self> {
        match v {
            0x01 => Some(Self::Stop),
            0x02 => Some(Self::EmergencyStop),
            0x03 => Some(Self::Pause),
            0x04 => Some(Self::Resume),
            0x05 => Some(Self::ProxyHandback),
            0x06 => Some(Self::ResetFault),
            _ => None,
        }
    }
}

/// Fast-lane safety command on `CMD_STOP_PAUSE`: `[seq: u8, op: u8]`.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub struct StopPauseCmd {
    pub seq: u8,
    pub op: StopPauseOp,
}

impl StopPauseCmd {
    /// Parse a `CMD_STOP_PAUSE` payload. Tolerates trailing pad bytes (>= 2 B)
    /// so safety stop never fails due to client padding.
    pub fn parse(raw: &[u8]) -> Option<Self> {
        if raw.len() < 2 {
            return None;
        }
        let op = StopPauseOp::from_u8(raw[1])?;
        Some(Self { seq: raw[0], op })
    }

    pub const fn encode(self) -> [u8; 2] {
        [self.seq, self.op as u8]
    }
}

// --- CMD_CONTROL (char_id = 2) ----------------------------------------------

pub const OP_HEARTBEAT: u8 = 0x01;
pub const OP_SET_SPEED: u8 = 0x02;
pub const OP_SET_INCLINE: u8 = 0x03;
pub const OP_SET_EMULATE: u8 = 0x04;
pub const OP_SET_USER_METRICS: u8 = 0x05;
pub const OP_QUICK_START: u8 = 0x06;
pub const OP_PROG_BEGIN: u8 = 0x07;
pub const OP_PROG_CHUNK: u8 = 0x08;
pub const OP_PROG_COMMIT: u8 = 0x09;
pub const OP_INTERVAL_OP: u8 = 0x0A;
pub const OP_HRM_OP: u8 = 0x0B;
pub const OP_ACK_RUN: u8 = 0x0C;
pub const OP_AUTH_SESSION: u8 = 0x0D;

pub const PROG_FLAG_MANUAL: u8 = 0x01;

pub const PROG_COMMIT_LOAD_ONLY: u8 = 0;
pub const PROG_COMMIT_LOAD_AND_START: u8 = 1;
pub const PROG_COMMIT_REPLACE_ACTIVE: u8 = 2;

pub const INTERVAL_OP_SKIP: u8 = 1;
pub const INTERVAL_OP_PREV: u8 = 2;
pub const INTERVAL_OP_EXTEND: u8 = 3;
pub const INTERVAL_OP_ADJUST_DURATION: u8 = 4;
pub const INTERVAL_OP_START_LOADED: u8 = 5;

pub const HRM_OP_SCAN: u8 = 1;
pub const HRM_OP_FORGET: u8 = 2;
pub const HRM_OP_SELECT: u8 = 3;

pub const MAX_STAGED_INTERVALS: usize = 24;
pub const MAX_PROG_NAME_LEN: usize = 64;
pub const MAX_INTERVAL_NAME_LEN: usize = 24;
pub const MAX_HRM_ADDR_LEN: usize = 32;

/// Parsed `CMD_CONTROL` command body (envelope is `[seq: u8, op: u8, body...]`).
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum ControlCmd<'a> {
    Heartbeat,
    SetSpeed {
        speed_tenths: u16,
    },
    SetIncline {
        incline_half: i16,
    },
    SetEmulate {
        enabled: bool,
    },
    SetUserMetrics {
        weight_lbs: u16,
        vest_lbs: u16,
        ftms_override_allowed: bool,
    },
    QuickStart {
        speed_tenths: u16,
        incline_half: i16,
        duration_min: u16,
        weight_lbs: u16,
        vest_lbs: u16,
    },
    ProgBegin {
        total_intervals: u8,
        manual: bool,
        crc32: u32,
        weight_lbs: u16,
        vest_lbs: u16,
        name: &'a [u8],
    },
    ProgChunk {
        start_idx: u8,
        count: u8,
        raw_intervals: &'a [u8],
    },
    ProgCommit {
        action: u8,
    },
    IntervalOp {
        sub_op: u8,
        delta_s: i32,
    },
    HrmOp {
        sub_op: u8,
        addr: &'a [u8],
    },
    AckRun {
        run_seq: u32,
    },
    AuthSession {
        hmac: [u8; 32],
    },
}

/// Envelope pairing `seq` with a parsed [`ControlCmd`].
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub struct ControlFrame<'a> {
    pub seq: u8,
    pub cmd: ControlCmd<'a>,
}

fn parse_bool_byte(b: u8) -> Option<bool> {
    match b {
        0 => Some(false),
        1 => Some(true),
        _ => None,
    }
}

impl<'a> ControlCmd<'a> {
    pub const fn opcode(&self) -> u8 {
        match self {
            Self::Heartbeat => OP_HEARTBEAT,
            Self::SetSpeed { .. } => OP_SET_SPEED,
            Self::SetIncline { .. } => OP_SET_INCLINE,
            Self::SetEmulate { .. } => OP_SET_EMULATE,
            Self::SetUserMetrics { .. } => OP_SET_USER_METRICS,
            Self::QuickStart { .. } => OP_QUICK_START,
            Self::ProgBegin { .. } => OP_PROG_BEGIN,
            Self::ProgChunk { .. } => OP_PROG_CHUNK,
            Self::ProgCommit { .. } => OP_PROG_COMMIT,
            Self::IntervalOp { .. } => OP_INTERVAL_OP,
            Self::HrmOp { .. } => OP_HRM_OP,
            Self::AckRun { .. } => OP_ACK_RUN,
            Self::AuthSession { .. } => OP_AUTH_SESSION,
        }
    }

    /// Parse `[seq: u8, op: u8, body...]` into `(seq, ControlCmd)`.
    pub fn parse(raw: &'a [u8]) -> Option<(u8, Self)> {
        if raw.len() < 2 {
            return None;
        }
        let seq = raw[0];
        let op = raw[1];
        let body = &raw[2..];

        let cmd = match op {
            OP_HEARTBEAT => {
                if !body.is_empty() {
                    return None;
                }
                Self::Heartbeat
            }
            OP_SET_SPEED => {
                if body.len() != 2 {
                    return None;
                }
                Self::SetSpeed {
                    speed_tenths: u16::from_le_bytes([body[0], body[1]]),
                }
            }
            OP_SET_INCLINE => {
                if body.len() != 2 {
                    return None;
                }
                Self::SetIncline {
                    incline_half: i16::from_le_bytes([body[0], body[1]]),
                }
            }
            OP_SET_EMULATE => {
                if body.len() != 1 {
                    return None;
                }
                Self::SetEmulate {
                    enabled: parse_bool_byte(body[0])?,
                }
            }
            OP_SET_USER_METRICS => {
                if body.len() != 5 {
                    return None;
                }
                Self::SetUserMetrics {
                    weight_lbs: u16::from_le_bytes([body[0], body[1]]),
                    vest_lbs: u16::from_le_bytes([body[2], body[3]]),
                    ftms_override_allowed: parse_bool_byte(body[4])?,
                }
            }
            OP_QUICK_START => {
                if body.len() != 10 {
                    return None;
                }
                Self::QuickStart {
                    speed_tenths: u16::from_le_bytes([body[0], body[1]]),
                    incline_half: i16::from_le_bytes([body[2], body[3]]),
                    duration_min: u16::from_le_bytes([body[4], body[5]]),
                    weight_lbs: u16::from_le_bytes([body[6], body[7]]),
                    vest_lbs: u16::from_le_bytes([body[8], body[9]]),
                }
            }
            OP_PROG_BEGIN => {
                if body.len() < 11 {
                    return None;
                }
                let total_intervals = body[0];
                let flags = body[1];
                let crc32 = u32::from_le_bytes([body[2], body[3], body[4], body[5]]);
                let weight_lbs = u16::from_le_bytes([body[6], body[7]]);
                let vest_lbs = u16::from_le_bytes([body[8], body[9]]);
                let name_len = body[10] as usize;
                if name_len > MAX_PROG_NAME_LEN || body.len() != 11 + name_len {
                    return None;
                }
                Self::ProgBegin {
                    total_intervals,
                    manual: (flags & PROG_FLAG_MANUAL) != 0,
                    crc32,
                    weight_lbs,
                    vest_lbs,
                    name: &body[11..11 + name_len],
                }
            }
            OP_PROG_CHUNK => {
                if body.len() < 2 {
                    return None;
                }
                Self::ProgChunk {
                    start_idx: body[0],
                    count: body[1],
                    raw_intervals: &body[2..],
                }
            }
            OP_PROG_COMMIT => {
                if body.len() != 1 {
                    return None;
                }
                let action = body[0];
                if action > PROG_COMMIT_REPLACE_ACTIVE {
                    return None;
                }
                Self::ProgCommit { action }
            }
            OP_INTERVAL_OP => {
                if body.len() != 5 {
                    return None;
                }
                let sub_op = body[0];
                if !(INTERVAL_OP_SKIP..=INTERVAL_OP_START_LOADED).contains(&sub_op) {
                    return None;
                }
                let delta_s = i32::from_le_bytes([body[1], body[2], body[3], body[4]]);
                Self::IntervalOp { sub_op, delta_s }
            }
            OP_HRM_OP => {
                if body.is_empty() {
                    return None;
                }
                let sub_op = body[0];
                let addr = &body[1..];
                match sub_op {
                    HRM_OP_SCAN | HRM_OP_FORGET => {
                        if !addr.is_empty() {
                            return None;
                        }
                    }
                    HRM_OP_SELECT => {
                        if addr.is_empty() || addr.len() > MAX_HRM_ADDR_LEN {
                            return None;
                        }
                    }
                    _ => return None,
                }
                Self::HrmOp { sub_op, addr }
            }
            OP_ACK_RUN => {
                if body.len() != 4 {
                    return None;
                }
                Self::AckRun {
                    run_seq: u32::from_le_bytes([body[0], body[1], body[2], body[3]]),
                }
            }
            OP_AUTH_SESSION => {
                if body.len() != 32 {
                    return None;
                }
                let mut hmac = [0u8; 32];
                hmac.copy_from_slice(body);
                Self::AuthSession { hmac }
            }
            _ => return None,
        };

        Some((seq, cmd))
    }

    /// Encode `(seq, self)` into `out`, returning the encoded byte length.
    pub fn encode(&self, seq: u8, out: &mut [u8]) -> Option<usize> {
        let len = match *self {
            Self::Heartbeat => 2,
            Self::SetSpeed { .. } | Self::SetIncline { .. } => 4,
            Self::SetEmulate { .. } | Self::ProgCommit { .. } => 3,
            Self::SetUserMetrics { .. } | Self::IntervalOp { .. } => 7,
            Self::QuickStart { .. } => 12,
            Self::ProgBegin { name, .. } => {
                if name.len() > MAX_PROG_NAME_LEN {
                    return None;
                }
                13 + name.len()
            }
            Self::ProgChunk { raw_intervals, .. } => 4 + raw_intervals.len(),
            Self::HrmOp { sub_op, addr } => {
                match sub_op {
                    HRM_OP_SCAN | HRM_OP_FORGET if !addr.is_empty() => return None,
                    HRM_OP_SELECT if addr.is_empty() || addr.len() > MAX_HRM_ADDR_LEN => {
                        return None;
                    }
                    HRM_OP_SCAN | HRM_OP_FORGET | HRM_OP_SELECT => {}
                    _ => return None,
                }
                3 + addr.len()
            }
            Self::AckRun { .. } => 6,
            Self::AuthSession { .. } => 34,
        };
        if out.len() < len {
            return None;
        }
        out[0] = seq;
        out[1] = self.opcode();
        match *self {
            Self::Heartbeat => {}
            Self::SetSpeed { speed_tenths } => {
                out[2..4].copy_from_slice(&speed_tenths.to_le_bytes());
            }
            Self::SetIncline { incline_half } => {
                out[2..4].copy_from_slice(&incline_half.to_le_bytes());
            }
            Self::SetEmulate { enabled } => {
                out[2] = u8::from(enabled);
            }
            Self::SetUserMetrics {
                weight_lbs,
                vest_lbs,
                ftms_override_allowed,
            } => {
                out[2..4].copy_from_slice(&weight_lbs.to_le_bytes());
                out[4..6].copy_from_slice(&vest_lbs.to_le_bytes());
                out[6] = u8::from(ftms_override_allowed);
            }
            Self::QuickStart {
                speed_tenths,
                incline_half,
                duration_min,
                weight_lbs,
                vest_lbs,
            } => {
                out[2..4].copy_from_slice(&speed_tenths.to_le_bytes());
                out[4..6].copy_from_slice(&incline_half.to_le_bytes());
                out[6..8].copy_from_slice(&duration_min.to_le_bytes());
                out[8..10].copy_from_slice(&weight_lbs.to_le_bytes());
                out[10..12].copy_from_slice(&vest_lbs.to_le_bytes());
            }
            Self::ProgBegin {
                total_intervals,
                manual,
                crc32,
                weight_lbs,
                vest_lbs,
                name,
            } => {
                out[2] = total_intervals;
                out[3] = if manual { PROG_FLAG_MANUAL } else { 0 };
                out[4..8].copy_from_slice(&crc32.to_le_bytes());
                out[8..10].copy_from_slice(&weight_lbs.to_le_bytes());
                out[10..12].copy_from_slice(&vest_lbs.to_le_bytes());
                out[12] = name.len() as u8;
                out[13..13 + name.len()].copy_from_slice(name);
            }
            Self::ProgChunk {
                start_idx,
                count,
                raw_intervals,
            } => {
                out[2] = start_idx;
                out[3] = count;
                out[4..4 + raw_intervals.len()].copy_from_slice(raw_intervals);
            }
            Self::ProgCommit { action } => {
                if action > PROG_COMMIT_REPLACE_ACTIVE {
                    return None;
                }
                out[2] = action;
            }
            Self::IntervalOp { sub_op, delta_s } => {
                if !(INTERVAL_OP_SKIP..=INTERVAL_OP_START_LOADED).contains(&sub_op) {
                    return None;
                }
                out[2] = sub_op;
                out[3..7].copy_from_slice(&delta_s.to_le_bytes());
            }
            Self::HrmOp { sub_op, addr } => {
                out[2] = sub_op;
                out[3..3 + addr.len()].copy_from_slice(addr);
            }
            Self::AckRun { run_seq } => {
                out[2..6].copy_from_slice(&run_seq.to_le_bytes());
            }
            Self::AuthSession { hmac } => {
                out[2..34].copy_from_slice(&hmac);
            }
        }
        Some(len)
    }
}

impl<'a> ControlFrame<'a> {
    pub fn parse(raw: &'a [u8]) -> Option<Self> {
        let (seq, cmd) = ControlCmd::parse(raw)?;
        Some(Self { seq, cmd })
    }

    pub fn encode(&self, out: &mut [u8]) -> Option<usize> {
        self.cmd.encode(self.seq, out)
    }
}

// --- Packed Intervals & StagedProgram ---------------------------------------

/// Borrowed view of one packed interval inside `ProgChunk.raw_intervals`.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub struct PackedInterval<'a> {
    pub duration_s: u16,
    pub speed_tenths: u8,
    pub incline_half: i8,
    pub name: &'a [u8],
}

/// Parse one packed interval from the front of `raw`, returning
/// `(interval, remaining_bytes)` on success.
///
/// Wire layout: `[duration_s: u16 LE, speed_tenths: u8, incline_half: i8, name_len: u8, name[..name_len]]`.
pub fn parse_packed_interval(raw: &[u8]) -> Option<(PackedInterval<'_>, &[u8])> {
    if raw.len() < 5 {
        return None;
    }
    let duration_s = u16::from_le_bytes([raw[0], raw[1]]);
    let speed_tenths = raw[2];
    let incline_half = raw[3] as i8;
    let name_len = raw[4] as usize;
    if name_len > MAX_INTERVAL_NAME_LEN || raw.len() < 5 + name_len {
        return None;
    }
    let iv = PackedInterval {
        duration_s,
        speed_tenths,
        incline_half,
        name: &raw[5..5 + name_len],
    };
    Some((iv, &raw[5 + name_len..]))
}

/// Encode one [`PackedInterval`] into `out`, returning bytes written.
pub fn encode_packed_interval(iv: &PackedInterval<'_>, out: &mut [u8]) -> Option<usize> {
    if iv.name.len() > MAX_INTERVAL_NAME_LEN {
        return None;
    }
    let len = 5 + iv.name.len();
    if out.len() < len {
        return None;
    }
    out[0..2].copy_from_slice(&iv.duration_s.to_le_bytes());
    out[2] = iv.speed_tenths;
    out[3] = iv.incline_half as u8;
    out[4] = iv.name.len() as u8;
    out[5..len].copy_from_slice(iv.name);
    Some(len)
}

/// Zero-allocation iterator over packed intervals in a `ProgChunk` body.
#[derive(Clone, Copy, Debug)]
pub struct PackedIntervalIter<'a> {
    rest: &'a [u8],
    remaining_count: u8,
}

impl<'a> PackedIntervalIter<'a> {
    pub const fn new(raw_intervals: &'a [u8], count: u8) -> Self {
        Self {
            rest: raw_intervals,
            remaining_count: count,
        }
    }

    pub const fn remaining_bytes(&self) -> &'a [u8] {
        self.rest
    }
}

impl<'a> Iterator for PackedIntervalIter<'a> {
    type Item = Result<PackedInterval<'a>, ()>;

    fn next(&mut self) -> Option<Self::Item> {
        if self.remaining_count == 0 {
            return None;
        }
        self.remaining_count -= 1;
        match parse_packed_interval(self.rest) {
            Some((iv, next_rest)) => {
                self.rest = next_rest;
                Some(Ok(iv))
            }
            None => {
                self.remaining_count = 0;
                Some(Err(()))
            }
        }
    }
}

/// Fixed-size owned interval inside [`StagedProgram`].
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub struct StagedInterval {
    pub duration_s: u16,
    pub speed_tenths: u8,
    pub incline_half: i8,
    pub name_len: u8,
    pub name: [u8; MAX_INTERVAL_NAME_LEN],
}

impl StagedInterval {
    pub const EMPTY: Self = Self {
        duration_s: 0,
        speed_tenths: 0,
        incline_half: 0,
        name_len: 0,
        name: [0u8; MAX_INTERVAL_NAME_LEN],
    };

    pub fn name_bytes(&self) -> &[u8] {
        let n = (self.name_len as usize).min(MAX_INTERVAL_NAME_LEN);
        &self.name[..n]
    }
}

/// Feed canonical program bytes into any byte consumer:
/// `[total_intervals, flags, name_len, name_bytes..., for each interval: duration_s_le(2B), speed_tenths(1B), incline_half(1B), iv_name_len(1B), iv_name_bytes...]`.
fn feed_canonical_program<F: FnMut(&[u8])>(
    total_intervals: u8,
    flags: u8,
    name: &[u8],
    intervals: &[StagedInterval],
    mut f: F,
) {
    let n_len = name.len().min(MAX_PROG_NAME_LEN);
    f(&[total_intervals, flags, n_len as u8]);
    f(&name[..n_len]);
    let count = (total_intervals as usize).min(intervals.len());
    for iv in &intervals[..count] {
        let iv_name = iv.name_bytes();
        let dur = iv.duration_s.to_le_bytes();
        f(&[
            dur[0],
            dur[1],
            iv.speed_tenths,
            iv.incline_half as u8,
            iv_name.len() as u8,
        ]);
        f(iv_name);
    }
}

/// Compute canonical program CRC-32 over packed interval slices (useful for
/// both firmware and clients building `ProgBegin`).
pub fn compute_program_crc32(manual: bool, name: &[u8], intervals: &[PackedInterval<'_>]) -> u32 {
    let mut crc = Crc32::new();
    let total = intervals.len().min(MAX_STAGED_INTERVALS) as u8;
    let flags = if manual { PROG_FLAG_MANUAL } else { 0 };
    let n_len = name.len().min(MAX_PROG_NAME_LEN);
    crc.update(&[total, flags, n_len as u8]);
    crc.update(&name[..n_len]);
    for iv in &intervals[..total as usize] {
        let iv_len = iv.name.len().min(MAX_INTERVAL_NAME_LEN);
        let dur = iv.duration_s.to_le_bytes();
        crc.update(&[
            dur[0],
            dur[1],
            iv.speed_tenths,
            iv.incline_half as u8,
            iv_len as u8,
        ]);
        crc.update(&iv.name[..iv_len]);
    }
    crc.finalize()
}

/// Compute canonical non-zero `program_crc16` over packed interval slices.
pub fn compute_program_crc16(manual: bool, name: &[u8], intervals: &[PackedInterval<'_>]) -> u16 {
    if intervals.is_empty() {
        return 0;
    }
    let mut crc = Crc16::new();
    let total = intervals.len().min(MAX_STAGED_INTERVALS) as u8;
    let flags = if manual { PROG_FLAG_MANUAL } else { 0 };
    let n_len = name.len().min(MAX_PROG_NAME_LEN);
    crc.update(&[total, flags, n_len as u8]);
    crc.update(&name[..n_len]);
    for iv in &intervals[..total as usize] {
        let iv_len = iv.name.len().min(MAX_INTERVAL_NAME_LEN);
        let dur = iv.duration_s.to_le_bytes();
        crc.update(&[
            dur[0],
            dur[1],
            iv.speed_tenths,
            iv.incline_half as u8,
            iv_len as u8,
        ]);
        crc.update(&iv.name[..iv_len]);
    }
    crc.finalize_nonzero()
}

/// Fixed-size zero-allocation staging buffer for multi-chunk `ProgBegin` /
/// `ProgChunk` / `ProgCommit` transfers (up to 24 intervals).
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub struct StagedProgram {
    pub active: bool,
    pub total_intervals: u8,
    pub flags: u8,
    pub expected_crc32: u32,
    pub weight_lbs: u16,
    pub vest_lbs: u16,
    pub name_len: u8,
    pub name: [u8; MAX_PROG_NAME_LEN],
    pub received_mask: u32,
    pub intervals: [StagedInterval; MAX_STAGED_INTERVALS],
}

impl StagedProgram {
    pub const fn new() -> Self {
        Self {
            active: false,
            total_intervals: 0,
            flags: 0,
            expected_crc32: 0,
            weight_lbs: 0,
            vest_lbs: 0,
            name_len: 0,
            name: [0u8; MAX_PROG_NAME_LEN],
            received_mask: 0,
            intervals: [StagedInterval::EMPTY; MAX_STAGED_INTERVALS],
        }
    }

    pub fn reset(&mut self) {
        *self = Self::new();
    }

    pub const fn manual(&self) -> bool {
        (self.flags & PROG_FLAG_MANUAL) != 0
    }

    pub fn name_bytes(&self) -> &[u8] {
        let n = (self.name_len as usize).min(MAX_PROG_NAME_LEN);
        &self.name[..n]
    }

    pub fn intervals_slice(&self) -> &[StagedInterval] {
        let n = (self.total_intervals as usize).min(MAX_STAGED_INTERVALS);
        &self.intervals[..n]
    }

    /// Begin staging a new program. Returns `false` if header parameters are
    /// out of bounds (`total_intervals == 0 || > 24` or `name.len() > 64`).
    pub fn begin(
        &mut self,
        total_intervals: u8,
        manual: bool,
        expected_crc32: u32,
        weight_lbs: u16,
        vest_lbs: u16,
        name: &[u8],
    ) -> bool {
        if total_intervals == 0
            || (total_intervals as usize) > MAX_STAGED_INTERVALS
            || name.len() > MAX_PROG_NAME_LEN
        {
            return false;
        }
        self.reset();
        self.active = true;
        self.total_intervals = total_intervals;
        self.flags = if manual { PROG_FLAG_MANUAL } else { 0 };
        self.expected_crc32 = expected_crc32;
        self.weight_lbs = weight_lbs;
        self.vest_lbs = vest_lbs;
        self.name_len = name.len() as u8;
        self.name[..name.len()].copy_from_slice(name);
        true
    }

    /// Apply a `ProgChunk` atomically: validates every packed interval and exact
    /// byte consumption before mutating any slot.
    pub fn push_chunk(&mut self, start_idx: u8, count: u8, raw_intervals: &[u8]) -> bool {
        if !self.active || count == 0 {
            return false;
        }
        let end_idx = (start_idx as usize).saturating_add(count as usize);
        if end_idx > (self.total_intervals as usize) || end_idx > MAX_STAGED_INTERVALS {
            return false;
        }

        // First pass: validate entire chunk without mutating state.
        let mut iter = PackedIntervalIter::new(raw_intervals, count);
        let mut parsed = 0u8;
        for item in &mut iter {
            if item.is_err() {
                return false;
            }
            parsed += 1;
        }
        if parsed != count || !iter.remaining_bytes().is_empty() {
            return false;
        }

        // Second pass: copy validated intervals into fixed slots.
        let mut rest = raw_intervals;
        for i in 0..(count as usize) {
            let Some((iv, next_rest)) = parse_packed_interval(rest) else {
                return false;
            };
            rest = next_rest;
            let idx = (start_idx as usize) + i;
            let mut slot = StagedInterval::EMPTY;
            slot.duration_s = iv.duration_s;
            slot.speed_tenths = iv.speed_tenths;
            slot.incline_half = iv.incline_half;
            slot.name_len = iv.name.len() as u8;
            slot.name[..iv.name.len()].copy_from_slice(iv.name);
            self.intervals[idx] = slot;
            self.received_mask |= 1u32 << idx;
        }
        true
    }

    /// True when all `0..total_intervals` slots have been populated.
    pub const fn is_complete(&self) -> bool {
        if !self.active || self.total_intervals == 0 || self.total_intervals > 24 {
            return false;
        }
        let full_mask = (1u32 << self.total_intervals) - 1;
        (self.received_mask & full_mask) == full_mask
    }

    /// Canonical IEEE CRC-32 over the staged program.
    pub fn canonical_crc32(&self) -> u32 {
        let mut crc = Crc32::new();
        feed_canonical_program(
            self.total_intervals,
            self.flags,
            self.name_bytes(),
            &self.intervals,
            |b| crc.update(b),
        );
        crc.finalize()
    }

    /// Canonical non-zero CRC-16-CCITT over the staged program.
    pub fn canonical_crc16(&self) -> u16 {
        if !self.active || self.total_intervals == 0 {
            return 0;
        }
        let mut crc = Crc16::new();
        feed_canonical_program(
            self.total_intervals,
            self.flags,
            self.name_bytes(),
            &self.intervals,
            |b| crc.update(b),
        );
        crc.finalize_nonzero()
    }

    /// Verify completeness and `expected_crc32`; returns `Some(program_crc16)`
    /// on success.
    pub fn verify(&self) -> Option<u16> {
        if !self.is_complete() {
            return None;
        }
        if self.canonical_crc32() != self.expected_crc32 {
            return None;
        }
        Some(self.canonical_crc16())
    }
}

impl Default for StagedProgram {
    fn default() -> Self {
        Self::new()
    }
}

// --- STATE_NOTIFY (char_id = 3, fixed 44 B) ---------------------------------

pub const STATE_MAGIC: [u8; 2] = *b"TS";
pub const STATE_VERSION: u8 = 1;
pub const STATE_FRAME_LEN: usize = 44;

pub const MODE_PROXY: u8 = 0;
pub const MODE_EMULATE: u8 = 1;
pub const MODE_EXITING: u8 = 2;
pub const MODE_FAULT: u8 = 3;

pub const STATE_FLAG_RELAY: u16 = 1 << 0;
pub const STATE_FLAG_FAULT: u16 = 1 << 1;
pub const STATE_FLAG_INHIBITED: u16 = 1 << 2;
pub const STATE_FLAG_TREAD_OK: u16 = 1 << 3;
pub const STATE_FLAG_RUNNING: u16 = 1 << 4;
pub const STATE_FLAG_PAUSED: u16 = 1 << 5;
pub const STATE_FLAG_COMPLETED: u16 = 1 << 6;
pub const STATE_FLAG_HRM_CONNECTED: u16 = 1 << 7;
pub const STATE_FLAG_LAST_RUN_PENDING: u16 = 1 << 8;
pub const STATE_FLAG_MANUAL: u16 = 1 << 9;
pub const STATE_FLAG_AUTH_REQUIRED: u16 = 1 << 10;
pub const STATE_FLAG_AUTH_OK: u16 = 1 << 11;
pub const STATE_FLAG_FTMS_OVERRIDE: u16 = 1 << 12;
/// The safety controller's own console-freshness rule (`console_is_fresh`,
/// the one that refuses emulate entry `console_not_fresh`) says the console is
/// fresh. The app shows "treadmill connected" only with both this and
/// [`STATE_FLAG_TREAD_OK`] (owner decision bd precor-9_3x-2bxg). Reported
/// only: it changes nothing the controller allows.
pub const STATE_FLAG_CONSOLE_FRESH: u16 = 1 << 13;

/// Fixed 44-byte little-endian `STATE_NOTIFY` telemetry frame.
#[derive(Clone, Copy, PartialEq, Eq, Debug, Default)]
pub struct StateFrame {
    pub mode: u8,
    pub flags: u16,
    pub state_seq: u16,
    pub last_cmd_seq_ack: u8,
    pub motor_err_code: u8,
    pub emu_speed_tenths: u16,
    pub emu_incline_half: i16,
    pub bus_speed_tenths: i16,
    pub bus_incline_half: i16,
    pub hr_bpm: u8,
    pub cur_interval: u8,
    pub iv_elapsed_s: u16,
    pub total_elapsed_s: u32,
    pub total_duration_s: u32,
    pub session_elapsed_s: u32,
    pub distance_mm: u32,
    pub vert_tenths_ft: u16,
    pub calories: u16,
    pub program_crc16: u16,
}

impl StateFrame {
    pub fn encode(&self, out: &mut [u8; STATE_FRAME_LEN]) {
        out[0..2].copy_from_slice(&STATE_MAGIC);
        out[2] = STATE_VERSION;
        out[3] = self.mode;
        out[4..6].copy_from_slice(&self.flags.to_le_bytes());
        out[6..8].copy_from_slice(&self.state_seq.to_le_bytes());
        out[8] = self.last_cmd_seq_ack;
        out[9] = self.motor_err_code;
        out[10..12].copy_from_slice(&self.emu_speed_tenths.to_le_bytes());
        out[12..14].copy_from_slice(&self.emu_incline_half.to_le_bytes());
        out[14..16].copy_from_slice(&self.bus_speed_tenths.to_le_bytes());
        out[16..18].copy_from_slice(&self.bus_incline_half.to_le_bytes());
        out[18] = self.hr_bpm;
        out[19] = self.cur_interval;
        out[20..22].copy_from_slice(&self.iv_elapsed_s.to_le_bytes());
        out[22..26].copy_from_slice(&self.total_elapsed_s.to_le_bytes());
        out[26..30].copy_from_slice(&self.total_duration_s.to_le_bytes());
        out[30..34].copy_from_slice(&self.session_elapsed_s.to_le_bytes());
        out[34..38].copy_from_slice(&self.distance_mm.to_le_bytes());
        out[38..40].copy_from_slice(&self.vert_tenths_ft.to_le_bytes());
        out[40..42].copy_from_slice(&self.calories.to_le_bytes());
        out[42..44].copy_from_slice(&self.program_crc16.to_le_bytes());
    }

    pub fn decode(raw: &[u8]) -> Option<Self> {
        if raw.len() != STATE_FRAME_LEN {
            return None;
        }
        if raw[0..2] != STATE_MAGIC || raw[2] != STATE_VERSION {
            return None;
        }
        Some(Self {
            mode: raw[3],
            flags: u16::from_le_bytes([raw[4], raw[5]]),
            state_seq: u16::from_le_bytes([raw[6], raw[7]]),
            last_cmd_seq_ack: raw[8],
            motor_err_code: raw[9],
            emu_speed_tenths: u16::from_le_bytes([raw[10], raw[11]]),
            emu_incline_half: i16::from_le_bytes([raw[12], raw[13]]),
            bus_speed_tenths: i16::from_le_bytes([raw[14], raw[15]]),
            bus_incline_half: i16::from_le_bytes([raw[16], raw[17]]),
            hr_bpm: raw[18],
            cur_interval: raw[19],
            iv_elapsed_s: u16::from_le_bytes([raw[20], raw[21]]),
            total_elapsed_s: u32::from_le_bytes([raw[22], raw[23], raw[24], raw[25]]),
            total_duration_s: u32::from_le_bytes([raw[26], raw[27], raw[28], raw[29]]),
            session_elapsed_s: u32::from_le_bytes([raw[30], raw[31], raw[32], raw[33]]),
            distance_mm: u32::from_le_bytes([raw[34], raw[35], raw[36], raw[37]]),
            vert_tenths_ft: u16::from_le_bytes([raw[38], raw[39]]),
            calories: u16::from_le_bytes([raw[40], raw[41]]),
            program_crc16: u16::from_le_bytes([raw[42], raw[43]]),
        })
    }
}

// --- BULK_STREAM (char_id = 4) ----------------------------------------------

pub const BULK_KIND_LOG_JSON: u8 = 1;
pub const BULK_KIND_PROG_JSON: u8 = 2;
pub const BULK_KIND_HRM_JSON: u8 = 3;
pub const BULK_KIND_LAST_RUN_JSON: u8 = 4;

pub const BULK_FLAG_EOF: u8 = 0x01;
pub const BULK_REQ_LEN: usize = 4;
pub const BULK_CHUNK_HEADER_LEN: usize = 4;

/// Write request on `BULK_STREAM`: `[req_id: u8, kind: u8, arg: u16 LE]`.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub struct BulkReq {
    pub req_id: u8,
    pub kind: u8,
    pub arg: u16,
}

impl BulkReq {
    pub fn parse(raw: &[u8]) -> Option<Self> {
        if raw.len() != BULK_REQ_LEN || raw[1] == 0 {
            return None;
        }
        Some(Self {
            req_id: raw[0],
            kind: raw[1],
            arg: u16::from_le_bytes([raw[2], raw[3]]),
        })
    }

    pub const fn encode(self) -> [u8; BULK_REQ_LEN] {
        let arg = self.arg.to_le_bytes();
        [self.req_id, self.kind, arg[0], arg[1]]
    }
}

/// Encode a `BULK_STREAM` notification chunk:
/// `[req_id: u8, chunk_idx: u16 LE, flags: u8 (bit0 = EOF), payload...]`.
pub fn encode_bulk_chunk(
    req_id: u8,
    chunk_idx: u16,
    eof: bool,
    payload: &[u8],
    out: &mut [u8],
) -> Option<usize> {
    let total = BULK_CHUNK_HEADER_LEN.checked_add(payload.len())?;
    if out.len() < total {
        return None;
    }
    out[0] = req_id;
    out[1..3].copy_from_slice(&chunk_idx.to_le_bytes());
    out[3] = if eof { BULK_FLAG_EOF } else { 0 };
    out[BULK_CHUNK_HEADER_LEN..total].copy_from_slice(payload);
    Some(total)
}

/// Decoded `BULK_STREAM` notification chunk.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub struct BulkChunk<'a> {
    pub req_id: u8,
    pub chunk_idx: u16,
    pub eof: bool,
    pub payload: &'a [u8],
}

impl<'a> BulkChunk<'a> {
    pub fn parse(raw: &'a [u8]) -> Option<Self> {
        if raw.len() < BULK_CHUNK_HEADER_LEN {
            return None;
        }
        Some(Self {
            req_id: raw[0],
            chunk_idx: u16::from_le_bytes([raw[1], raw[2]]),
            eof: (raw[3] & BULK_FLAG_EOF) != 0,
            payload: &raw[BULK_CHUNK_HEADER_LEN..],
        })
    }
}

// --- OTA_CTRL (char_id = 5) & OTA_DATA (char_id = 6) ------------------------

pub const OTA_CTRL_READ_LEN: usize = 24;
pub const OTA_WINDOW_SIZE: usize = 4096;
pub const OTA_MAX_DATA_PAYLOAD: usize = 242;

pub const OTA_STATE_IDLE: u8 = 0;
pub const OTA_STATE_RECEIVING: u8 = 1;
pub const OTA_STATE_VERIFYING: u8 = 2;
pub const OTA_STATE_COMMITTED: u8 = 3;

pub const OTA_OP_BEGIN: u8 = 0x01;
pub const OTA_OP_SYNC_WINDOW: u8 = 0x02;
pub const OTA_OP_COMMIT: u8 = 0x03;
pub const OTA_OP_ABORT: u8 = 0x04;

pub const OTA_ACK_SYNC_WINDOW: u8 = 0x82;
pub const OTA_ACK_COMMIT: u8 = 0x83;
pub const OTA_ACK_ABORT: u8 = 0x84;

/// 24-byte `OTA_CTRL` read value:
/// `[state: u8, refusal: u8, slot: u8, confirmed: u8, received: u32 LE, nonce: [u8; 16]]`.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub struct OtaCtrlRead {
    pub state: u8,
    pub refusal: u8,
    pub slot: u8,
    pub confirmed: u8,
    pub received: u32,
    pub nonce: [u8; 16],
}

impl OtaCtrlRead {
    pub fn encode(&self, out: &mut [u8; OTA_CTRL_READ_LEN]) {
        out[0] = self.state;
        out[1] = self.refusal;
        out[2] = self.slot;
        out[3] = self.confirmed;
        out[4..8].copy_from_slice(&self.received.to_le_bytes());
        out[8..24].copy_from_slice(&self.nonce);
    }

    pub fn decode(raw: &[u8]) -> Option<Self> {
        if raw.len() != OTA_CTRL_READ_LEN {
            return None;
        }
        let mut nonce = [0u8; 16];
        nonce.copy_from_slice(&raw[8..24]);
        Some(Self {
            state: raw[0],
            refusal: raw[1],
            slot: raw[2],
            confirmed: raw[3],
            received: u32::from_le_bytes([raw[4], raw[5], raw[6], raw[7]]),
            nonce,
        })
    }
}

/// Write commands on `OTA_CTRL`.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum OtaCtrlCmd {
    /// `0x01`: `[0x01, total_size: u32 LE, image_sha256: 32 B, hmac: 32 B]` (69 B).
    Begin {
        total_size: u32,
        image_sha256: [u8; 32],
        hmac: [u8; 32],
    },
    /// `0x02`: `[0x02, offset: u32 LE, win_crc32: u32 LE]` (9 B) or
    /// `[0x02, offset: u32 LE, win_len: u16 LE, win_crc32: u32 LE]` (11 B).
    /// When `win_len == 0`, the receiver derives `min(4096, total_size - offset)`.
    SyncWindow {
        offset: u32,
        win_len: u16,
        win_crc32: u32,
    },
    /// `0x03`: finalize image SHA-256, mark boot partition, and reboot.
    Commit,
    /// `0x04`: abort active OTA session and release buffers.
    Abort,
}

impl OtaCtrlCmd {
    pub fn parse(raw: &[u8]) -> Option<Self> {
        let &op = raw.first()?;
        let body = &raw[1..];
        match op {
            OTA_OP_BEGIN => {
                if body.len() != 68 {
                    return None;
                }
                let total_size = u32::from_le_bytes([body[0], body[1], body[2], body[3]]);
                let mut image_sha256 = [0u8; 32];
                image_sha256.copy_from_slice(&body[4..36]);
                let mut hmac = [0u8; 32];
                hmac.copy_from_slice(&body[36..68]);
                Some(Self::Begin {
                    total_size,
                    image_sha256,
                    hmac,
                })
            }
            OTA_OP_SYNC_WINDOW => match body.len() {
                8 => {
                    let offset = u32::from_le_bytes([body[0], body[1], body[2], body[3]]);
                    let win_crc32 = u32::from_le_bytes([body[4], body[5], body[6], body[7]]);
                    Some(Self::SyncWindow {
                        offset,
                        win_len: 0,
                        win_crc32,
                    })
                }
                10 => {
                    let offset = u32::from_le_bytes([body[0], body[1], body[2], body[3]]);
                    let win_len = u16::from_le_bytes([body[4], body[5]]);
                    let win_crc32 = u32::from_le_bytes([body[6], body[7], body[8], body[9]]);
                    Some(Self::SyncWindow {
                        offset,
                        win_len,
                        win_crc32,
                    })
                }
                _ => None,
            },
            OTA_OP_COMMIT => {
                if !body.is_empty() {
                    return None;
                }
                Some(Self::Commit)
            }
            OTA_OP_ABORT => {
                if !body.is_empty() {
                    return None;
                }
                Some(Self::Abort)
            }
            _ => None,
        }
    }

    pub fn encode(&self, out: &mut [u8]) -> Option<usize> {
        match *self {
            Self::Begin {
                total_size,
                image_sha256,
                hmac,
            } => {
                if out.len() < 69 {
                    return None;
                }
                out[0] = OTA_OP_BEGIN;
                out[1..5].copy_from_slice(&total_size.to_le_bytes());
                out[5..37].copy_from_slice(&image_sha256);
                out[37..69].copy_from_slice(&hmac);
                Some(69)
            }
            Self::SyncWindow {
                offset,
                win_len,
                win_crc32,
            } => {
                if win_len == 0 {
                    if out.len() < 9 {
                        return None;
                    }
                    out[0] = OTA_OP_SYNC_WINDOW;
                    out[1..5].copy_from_slice(&offset.to_le_bytes());
                    out[5..9].copy_from_slice(&win_crc32.to_le_bytes());
                    Some(9)
                } else {
                    if out.len() < 11 {
                        return None;
                    }
                    out[0] = OTA_OP_SYNC_WINDOW;
                    out[1..5].copy_from_slice(&offset.to_le_bytes());
                    out[5..7].copy_from_slice(&win_len.to_le_bytes());
                    out[7..11].copy_from_slice(&win_crc32.to_le_bytes());
                    Some(11)
                }
            }
            Self::Commit => {
                if out.is_empty() {
                    return None;
                }
                out[0] = OTA_OP_COMMIT;
                Some(1)
            }
            Self::Abort => {
                if out.is_empty() {
                    return None;
                }
                out[0] = OTA_OP_ABORT;
                Some(1)
            }
        }
    }
}

/// 6-byte `OTA_CTRL` notification/indication ack:
/// `[ack_op: u8, status: u8, received: u32 LE]`.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub struct OtaCtrlAck {
    pub ack_op: u8,
    pub status: u8,
    pub received: u32,
}

impl OtaCtrlAck {
    pub const LEN: usize = 6;

    pub const fn encode(self) -> [u8; Self::LEN] {
        let r = self.received.to_le_bytes();
        [self.ack_op, self.status, r[0], r[1], r[2], r[3]]
    }

    pub fn decode(raw: &[u8]) -> Option<Self> {
        if raw.len() != Self::LEN {
            return None;
        }
        Some(Self {
            ack_op: raw[0],
            status: raw[1],
            received: u32::from_le_bytes([raw[2], raw[3], raw[4], raw[5]]),
        })
    }
}

/// Write Without Response packet on `OTA_DATA`:
/// `[win_rel_offset: u16 LE, data...]`.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub struct OtaDataChunk<'a> {
    pub win_rel_offset: u16,
    pub data: &'a [u8],
}

impl<'a> OtaDataChunk<'a> {
    pub fn parse(raw: &'a [u8]) -> Option<Self> {
        if raw.len() < 2 {
            return None;
        }
        let data = &raw[2..];
        if data.is_empty() || data.len() > OTA_MAX_DATA_PAYLOAD {
            return None;
        }
        let win_rel_offset = u16::from_le_bytes([raw[0], raw[1]]);
        if (win_rel_offset as usize).saturating_add(data.len()) > OTA_WINDOW_SIZE {
            return None;
        }
        Some(Self {
            win_rel_offset,
            data,
        })
    }

    pub fn encode(&self, out: &mut [u8]) -> Option<usize> {
        if self.data.is_empty() || self.data.len() > OTA_MAX_DATA_PAYLOAD {
            return None;
        }
        if (self.win_rel_offset as usize).saturating_add(self.data.len()) > OTA_WINDOW_SIZE {
            return None;
        }
        let total = 2 + self.data.len();
        if out.len() < total {
            return None;
        }
        out[0..2].copy_from_slice(&self.win_rel_offset.to_le_bytes());
        out[2..total].copy_from_slice(self.data);
        Some(total)
    }
}

// --- Unit Tests -------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;

    fn hex_to_bytes<const N: usize>(hex: &str) -> [u8; N] {
        assert_eq!(hex.len(), N * 2);
        let mut out = [0u8; N];
        let b = hex.as_bytes();
        for i in 0..N {
            let hi = (b[i * 2] as char).to_digit(16).unwrap() as u8;
            let lo = (b[i * 2 + 1] as char).to_digit(16).unwrap() as u8;
            out[i] = (hi << 4) | lo;
        }
        out
    }

    /// bd precor-9_3x-2bxg: the app reads console freshness from bit 13
    /// (`FLAG_CONSOLE_FRESH = 1 shl 13`, feat/ble-only-app). The bit is part of
    /// the wire contract, and no other STATE_FLAG_* may share it.
    #[test]
    fn console_fresh_flag_is_bit_13_and_collides_with_no_other_state_flag() {
        assert_eq!(STATE_FLAG_CONSOLE_FRESH, 1 << 13);
        let all = [
            STATE_FLAG_RELAY,
            STATE_FLAG_FAULT,
            STATE_FLAG_INHIBITED,
            STATE_FLAG_TREAD_OK,
            STATE_FLAG_RUNNING,
            STATE_FLAG_PAUSED,
            STATE_FLAG_COMPLETED,
            STATE_FLAG_HRM_CONNECTED,
            STATE_FLAG_LAST_RUN_PENDING,
            STATE_FLAG_MANUAL,
            STATE_FLAG_AUTH_REQUIRED,
            STATE_FLAG_AUTH_OK,
            STATE_FLAG_FTMS_OVERRIDE,
            STATE_FLAG_CONSOLE_FRESH,
        ];
        let mut seen: u16 = 0;
        for f in all {
            assert_eq!(f.count_ones(), 1, "{f:#06x} is not a single bit");
            assert_eq!(seen & f, 0, "{f:#06x} collides with another STATE_FLAG_*");
            seen |= f;
        }
    }

    #[test]
    fn uuids_match_rfc4122_and_nimble_le_order() {
        let svc_be = hex_to_bytes::<16>("7472656464794001800000805f9b34fb");
        assert_eq!(SERVICE_UUID_BE, svc_be);
        let mut svc_le = svc_be;
        svc_le.reverse();
        assert_eq!(SERVICE_UUID_LE, svc_le);
        // ASCII "treddy" prefix
        assert_eq!(&SERVICE_UUID_BE[0..6], b"treddy");

        let expected = [
            (CHAR_ID_CMD_STOP_PAUSE, CHAR_CMD_STOP_PAUSE_UUID_BE, CHAR_CMD_STOP_PAUSE_UUID_LE, 0x02),
            (CHAR_ID_CMD_CONTROL, CHAR_CMD_CONTROL_UUID_BE, CHAR_CMD_CONTROL_UUID_LE, 0x03),
            (CHAR_ID_STATE_NOTIFY, CHAR_STATE_NOTIFY_UUID_BE, CHAR_STATE_NOTIFY_UUID_LE, 0x04),
            (CHAR_ID_BULK_STREAM, CHAR_BULK_STREAM_UUID_BE, CHAR_BULK_STREAM_UUID_LE, 0x05),
            (CHAR_ID_OTA_CTRL, CHAR_OTA_CTRL_UUID_BE, CHAR_OTA_CTRL_UUID_LE, 0x06),
            (CHAR_ID_OTA_DATA, CHAR_OTA_DATA_UUID_BE, CHAR_OTA_DATA_UUID_LE, 0x07),
        ];
        for (id, be, le, low_byte) in expected {
            assert_eq!(be[6], 0x40);
            assert_eq!(be[7], low_byte);
            let mut rev = be;
            rev.reverse();
            assert_eq!(le, rev);
            assert_eq!(char_id_to_uuid_le(id), Some(le));
        }
        assert_eq!(char_id_to_uuid_le(0), None);
        assert_eq!(char_id_to_uuid_le(7), None);
    }

    #[test]
    fn att_error_constants_are_exact() {
        assert_eq!(ATT_OK, 0x00);
        let errs = [
            ATT_ERR_BAD_FORMAT,
            ATT_ERR_NOT_OWNER,
            ATT_ERR_INHIBITED,
            ATT_ERR_REFUSED,
            ATT_ERR_EXITING,
            ATT_ERR_GEN_EXHAUSTED,
            ATT_ERR_PROXY_ONLY,
            ATT_ERR_CONSOLE_HAS_BELT,
            ATT_ERR_AUTH_REQUIRED,
            ATT_ERR_BUSY,
            ATT_ERR_NO_PAUSED_PROG,
            ATT_ERR_FAULT_LATCHED,
        ];
        for (i, &code) in errs.iter().enumerate() {
            assert_eq!(code, 0x80 + (i as u8));
        }
    }

    #[test]
    fn crc32_ieee_vectors_and_streaming() {
        assert_eq!(crc32_ieee(b""), 0x0000_0000);
        assert_eq!(crc32_ieee(b"123456789"), 0xCBF4_3926);

        let mut c = Crc32::new();
        c.update(b"1234");
        c.update(b"56");
        c.update(b"789");
        assert_eq!(c.finalize(), 0xCBF4_3926);
    }

    #[test]
    fn crc16_ccitt_vectors_and_nonzero_remap() {
        assert_eq!(crc16_ccitt(b""), 0xFFFF);
        assert_eq!(crc16_ccitt(b"123456789"), 0x29B1);
        assert_eq!(crc16_ccitt_nonzero(b"123456789"), 0x29B1);

        let mut c = Crc16::new();
        c.update(b"123");
        c.update(b"456789");
        assert_eq!(c.finalize_raw(), 0x29B1);
        assert_eq!(c.finalize_nonzero(), 0x29B1);

        // Appending the big-endian CRC-16 to any message yields raw CRC-16 == 0.
        let msg = b"123456789";
        let crc = crc16_ccitt(msg);
        let mut zero_msg = [0u8; 11];
        zero_msg[..9].copy_from_slice(msg);
        zero_msg[9..11].copy_from_slice(&crc.to_be_bytes());
        assert_eq!(crc16_ccitt(&zero_msg), 0x0000);
        assert_eq!(crc16_ccitt_nonzero(&zero_msg), 0x0001);
    }

    #[test]
    fn sha256_fips_180_4_vectors_and_streaming() {
        // Empty string
        assert_eq!(
            sha256(b""),
            hex_to_bytes::<32>("e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855")
        );
        // "abc"
        assert_eq!(
            sha256(b"abc"),
            hex_to_bytes::<32>("ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad")
        );
        // 448-bit (56-byte) boundary message (forces extra padding block)
        assert_eq!(
            sha256(b"abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq"),
            hex_to_bytes::<32>("248d6a61d20638b8e5c026930c3e6039a33ce45964ff2167f6ecedd419db06c1")
        );
        // Two-block message (112 bytes)
        let msg112 = b"abcdefghbcdefghicdefghijdefghijkefghijklfghijklmghijklmnhijklmnoijklmnopjklmnopqklmnopqrlmnopqrsmnopqrstnopqrstu";
        let want112 =
            hex_to_bytes::<32>("cf5b16a778af8380036ce59e7b0492370b249b11e8f07a51afac45037afee9d1");
        assert_eq!(sha256(msg112), want112);

        // Streaming across various awkward chunk sizes must match one-shot.
        for chunk_size in [1usize, 3, 7, 13, 55, 56, 63, 64, 65] {
            let mut h = Sha256::new();
            for chunk in msg112.chunks(chunk_size) {
                h.update(chunk);
            }
            assert_eq!(h.finalize(), want112);
        }

        // 1,000,000 'a's (FIPS 180-4 long vector)
        let mut h = Sha256::new();
        let block = [b'a'; 1000];
        for _ in 0..1000 {
            h.update(&block);
        }
        assert_eq!(
            h.finalize(),
            hex_to_bytes::<32>("cdc76e5c9914fb9281a1c7e284d73e67f1809a48a497200e046d39ccc7112cd0")
        );
    }

    #[test]
    fn hmac_sha256_rfc4231_vectors() {
        // Test Case 1
        let k1 = [0x0bu8; 20];
        assert_eq!(
            hmac_sha256(&k1, b"Hi There"),
            hex_to_bytes::<32>("b0344c61d8db38535ca8afceaf0bf12b881dc200c9833da726e9376c2e32cff7")
        );

        // Test Case 2
        assert_eq!(
            hmac_sha256(b"Jefe", b"what do ya want for nothing?"),
            hex_to_bytes::<32>("5bdcc146bf60754e6a042426089575c75a003f089d2739839dec58b964ec3843")
        );

        // Test Case 3
        let k3 = [0xaau8; 20];
        let d3 = [0xddu8; 50];
        assert_eq!(
            hmac_sha256(&k3, &d3),
            hex_to_bytes::<32>("773ea91e36800e46854db8ebd09181a72959098b3ef8c122d9635514ced565fe")
        );

        // Test Case 4
        let k4 = hex_to_bytes::<25>("0102030405060708090a0b0c0d0e0f10111213141516171819");
        let d4 = [0xcdu8; 50];
        assert_eq!(
            hmac_sha256(&k4, &d4),
            hex_to_bytes::<32>("82558a389a443c0ea4cc819899f2083a85f0faa3e578f8077a2e3ff46729665b")
        );

        // Test Case 6 (key > 64 bytes: 131 bytes of 0xaa)
        let k6 = [0xaau8; 131];
        assert_eq!(
            hmac_sha256(
                &k6,
                b"Test Using Larger Than Block-Size Key - Hash Key First"
            ),
            hex_to_bytes::<32>("60e431591ee0b67f0d8a26aacbf5b77f8e0bc6213728c5140546040f0ee37f54")
        );

        // Test Case 7 (key > 64 bytes and data > 64 bytes)
        assert_eq!(
            hmac_sha256(
                &k6,
                b"This is a test using a larger than block-size key and a larger than block-size data. The key needs to be hashed before being used by the HMAC algorithm."
            ),
            hex_to_bytes::<32>("9b09ffa71b942fcb27635fbcd5b0e944bfdc63644f0713938a7f51535c3a35e2")
        );
    }

    #[test]
    fn ct_eq32_and_kdf_auth_helpers() {
        let a = [0x42u8; 32];
        assert!(ct_eq32(&a, &a));
        for bit_byte in [0usize, 15, 31] {
            let mut b = a;
            b[bit_byte] ^= 0x01;
            assert!(!ct_eq32(&a, &b));
        }

        let raw_token = [0x11u8; 32];
        let k_ota = derive_ota_key(&raw_token);
        assert_eq!(
            k_ota,
            hex_to_bytes::<32>("2ef1680db3c45e0cd01eefec5d8979dbe0c9572bff48663770c5d7c719f9a64a")
        );

        let nonce = [0x22u8; 16];
        let total_size = 0x0012_3456u32;
        let img_sha = [0x33u8; 32];
        let ota_mac = ota_begin_hmac(&k_ota, &nonce, total_size, &img_sha);
        assert_eq!(
            ota_mac,
            hex_to_bytes::<32>("8677a3aebcca45c5303ecbfd0a4df08a5ae655199b6e0f63c0e69d6a397141b1")
        );

        let ctrl_mac = ctrl_auth_hmac(&k_ota, &nonce);
        assert_eq!(
            ctrl_mac,
            hex_to_bytes::<32>("3f784d4fcd9f24298335e2cbb0006ec64aa69d64ec429fb9d96699c4da49c9e0")
        );
    }

    #[test]
    fn stop_pause_round_trip_and_fuzz() {
        let ops = [
            StopPauseOp::Stop,
            StopPauseOp::EmergencyStop,
            StopPauseOp::Pause,
            StopPauseOp::Resume,
            StopPauseOp::ProxyHandback,
            StopPauseOp::ResetFault,
        ];
        for (i, op) in ops.iter().enumerate() {
            let cmd = StopPauseCmd {
                seq: (i as u8).wrapping_mul(17),
                op: *op,
            };
            let enc = cmd.encode();
            assert_eq!(StopPauseCmd::parse(&enc), Some(cmd));
            // Trailing pad bytes are tolerated on the safety lane.
            let padded = [enc[0], enc[1], 0xFF, 0x00];
            assert_eq!(StopPauseCmd::parse(&padded), Some(cmd));
        }

        assert_eq!(StopPauseCmd::parse(&[]), None);
        assert_eq!(StopPauseCmd::parse(&[1]), None);
        assert_eq!(StopPauseCmd::parse(&[1, 0]), None);
        assert_eq!(StopPauseCmd::parse(&[1, 7]), None);

        for b0 in 0u8..=255 {
            assert_eq!(StopPauseCmd::parse(&[b0]), None);
            for b1 in 0u8..=255 {
                let res = StopPauseCmd::parse(&[b0, b1]);
                assert_eq!(res.is_some(), (1..=6).contains(&b1));
            }
        }
    }

    #[test]
    fn control_cmd_round_trip_all_variants() {
        let mut buf = [0u8; 244];
        let cases: &[ControlCmd<'_>] = &[
            ControlCmd::Heartbeat,
            ControlCmd::SetSpeed { speed_tenths: 65 },
            ControlCmd::SetIncline { incline_half: -6 },
            ControlCmd::SetEmulate { enabled: true },
            ControlCmd::SetEmulate { enabled: false },
            ControlCmd::SetUserMetrics {
                weight_lbs: 175,
                vest_lbs: 20,
                ftms_override_allowed: true,
            },
            ControlCmd::QuickStart {
                speed_tenths: 50,
                incline_half: 4,
                duration_min: 30,
                weight_lbs: 160,
                vest_lbs: 0,
            },
            ControlCmd::ProgBegin {
                total_intervals: 3,
                manual: true,
                crc32: 0xDEAD_BEEF,
                weight_lbs: 170,
                vest_lbs: 10,
                name: b"Hill Repeats",
            },
            ControlCmd::ProgChunk {
                start_idx: 0,
                count: 1,
                raw_intervals: &[0x2C, 0x01, 50, 4, 4, b'W', b'a', b'r', b'm'],
            },
            ControlCmd::ProgCommit {
                action: PROG_COMMIT_LOAD_AND_START,
            },
            ControlCmd::IntervalOp {
                sub_op: INTERVAL_OP_ADJUST_DURATION,
                delta_s: -120,
            },
            ControlCmd::HrmOp {
                sub_op: HRM_OP_SCAN,
                addr: b"",
            },
            ControlCmd::HrmOp {
                sub_op: HRM_OP_FORGET,
                addr: b"",
            },
            ControlCmd::HrmOp {
                sub_op: HRM_OP_SELECT,
                addr: b"AA:BB:CC:DD:EE:FF",
            },
            ControlCmd::AckRun {
                run_seq: 0x0102_0304,
            },
            ControlCmd::AuthSession { hmac: [0xA5; 32] },
        ];

        for (i, &cmd) in cases.iter().enumerate() {
            let seq = (i as u8).wrapping_add(10);
            let n = cmd.encode(seq, &mut buf).expect("encode");
            let parsed = ControlCmd::parse(&buf[..n]).expect("parse");
            assert_eq!(parsed, (seq, cmd));
            // Truncating any byte must fail (except ProgChunk with variable body where n-1 still >= 4).
            if !matches!(cmd, ControlCmd::ProgChunk { .. } | ControlCmd::HrmOp { sub_op: HRM_OP_SELECT, .. }) {
                assert_eq!(ControlCmd::parse(&buf[..n - 1]), None);
            }
        }

        // Reject > 64-byte program name
        let long_name = [b'x'; 65];
        assert_eq!(
            ControlCmd::ProgBegin {
                total_intervals: 1,
                manual: false,
                crc32: 0,
                weight_lbs: 154,
                vest_lbs: 0,
                name: &long_name,
            }
            .encode(1, &mut buf),
            None
        );

        // Reject bad booleans / opcodes / sub-ops
        assert_eq!(ControlCmd::parse(&[1, OP_SET_EMULATE, 2]), None);
        assert_eq!(ControlCmd::parse(&[1, OP_PROG_COMMIT, 3]), None);
        assert_eq!(ControlCmd::parse(&[1, OP_INTERVAL_OP, 0, 0, 0, 0, 0]), None);
        assert_eq!(ControlCmd::parse(&[1, OP_INTERVAL_OP, 6, 0, 0, 0, 0]), None);
        assert_eq!(ControlCmd::parse(&[1, OP_HRM_OP, HRM_OP_SELECT]), None);
        assert_eq!(ControlCmd::parse(&[1, OP_HRM_OP, HRM_OP_SCAN, 0x01]), None);
    }

    #[test]
    fn staged_program_multi_chunk_and_crc_verification() {
        let ivs = [
            PackedInterval {
                duration_s: 300,
                speed_tenths: 35,
                incline_half: 2,
                name: b"Warmup",
            },
            PackedInterval {
                duration_s: 600,
                speed_tenths: 65,
                incline_half: -4,
                name: b"Downhill",
            },
            PackedInterval {
                duration_s: 180,
                speed_tenths: 25,
                incline_half: 0,
                name: b"Cooldown",
            },
        ];
        let prog_name = b"Tempo Test";
        let crc32 = compute_program_crc32(false, prog_name, &ivs);
        let crc16 = compute_program_crc16(false, prog_name, &ivs);
        assert_ne!(crc16, 0);

        let mut chunk0 = [0u8; 64];
        let n0 = encode_packed_interval(&ivs[0], &mut chunk0).unwrap();
        let n1 = encode_packed_interval(&ivs[1], &mut chunk0[n0..]).unwrap();
        let mut chunk1 = [0u8; 64];
        let n2 = encode_packed_interval(&ivs[2], &mut chunk1).unwrap();

        let mut staged = StagedProgram::new();
        assert!(!staged.begin(0, false, crc32, 160, 0, prog_name));
        assert!(!staged.begin(25, false, crc32, 160, 0, prog_name));
        assert!(staged.begin(3, false, crc32, 160, 10, prog_name));
        assert!(!staged.is_complete());
        assert_eq!(staged.verify(), None);

        // Out-of-order chunk 1 first, then chunk 0.
        assert!(staged.push_chunk(2, 1, &chunk1[..n2]));
        assert!(!staged.is_complete());
        // Malformed chunk (truncated) must be rejected atomically.
        assert!(!staged.push_chunk(0, 2, &chunk0[..n0 + n1 - 1]));
        assert_eq!(staged.received_mask, 1u32 << 2);

        assert!(staged.push_chunk(0, 2, &chunk0[..n0 + n1]));
        assert!(staged.is_complete());
        assert_eq!(staged.canonical_crc32(), crc32);
        assert_eq!(staged.canonical_crc16(), crc16);
        assert_eq!(staged.verify(), Some(crc16));
        assert_eq!(staged.intervals_slice()[1].incline_half, -4);
        assert_eq!(staged.intervals_slice()[1].name_bytes(), b"Downhill");

        // Wrong CRC32 must fail verification.
        staged.expected_crc32 ^= 1;
        assert_eq!(staged.verify(), None);
    }

    #[test]
    fn staged_program_accepts_full_24_intervals() {
        let iv = PackedInterval {
            duration_s: 60,
            speed_tenths: 50,
            incline_half: 2,
            name: b"Lap",
        };
        let ivs = [iv; 24];
        let crc32 = compute_program_crc32(true, b"24-Lap", &ivs);
        let mut staged = StagedProgram::new();
        assert!(staged.begin(24, true, crc32, 154, 0, b"24-Lap"));
        assert!(staged.manual());

        let mut raw = [0u8; 16];
        let n = encode_packed_interval(&iv, &mut raw).unwrap();
        for idx in 0..24u8 {
            assert!(staged.push_chunk(idx, 1, &raw[..n]));
        }
        assert!(staged.is_complete());
        assert!(staged.verify().is_some());
    }

    #[test]
    fn state_frame_exact_44_byte_layout_and_round_trip() {
        let frame = StateFrame {
            mode: MODE_EMULATE,
            flags: STATE_FLAG_RELAY | STATE_FLAG_TREAD_OK | STATE_FLAG_RUNNING,
            state_seq: 0x1234,
            last_cmd_seq_ack: 0x56,
            motor_err_code: 0x07,
            emu_speed_tenths: 65,
            emu_incline_half: -4,
            bus_speed_tenths: -1,
            bus_incline_half: 10,
            hr_bpm: 148,
            cur_interval: 2,
            iv_elapsed_s: 125,
            total_elapsed_s: 900,
            total_duration_s: 1800,
            session_elapsed_s: 905,
            distance_mm: 2_414_016,
            vert_tenths_ft: 345,
            calories: 210,
            program_crc16: 0x29B1,
        };
        let mut buf = [0u8; STATE_FRAME_LEN];
        frame.encode(&mut buf);

        assert_eq!(&buf[0..2], b"TS");
        assert_eq!(buf[2], 1);
        assert_eq!(buf[3], MODE_EMULATE);
        assert_eq!(u16::from_le_bytes([buf[4], buf[5]]), frame.flags);
        assert_eq!(u16::from_le_bytes([buf[6], buf[7]]), 0x1234);
        assert_eq!(buf[8], 0x56);
        assert_eq!(buf[9], 0x07);
        assert_eq!(u16::from_le_bytes([buf[10], buf[11]]), 65);
        assert_eq!(i16::from_le_bytes([buf[12], buf[13]]), -4);
        assert_eq!(i16::from_le_bytes([buf[14], buf[15]]), -1);
        assert_eq!(i16::from_le_bytes([buf[16], buf[17]]), 10);
        assert_eq!(buf[18], 148);
        assert_eq!(buf[19], 2);
        assert_eq!(u16::from_le_bytes([buf[20], buf[21]]), 125);
        assert_eq!(u32::from_le_bytes([buf[22], buf[23], buf[24], buf[25]]), 900);
        assert_eq!(u32::from_le_bytes([buf[26], buf[27], buf[28], buf[29]]), 1800);
        assert_eq!(u32::from_le_bytes([buf[30], buf[31], buf[32], buf[33]]), 905);
        assert_eq!(
            u32::from_le_bytes([buf[34], buf[35], buf[36], buf[37]]),
            2_414_016
        );
        assert_eq!(u16::from_le_bytes([buf[38], buf[39]]), 345);
        assert_eq!(u16::from_le_bytes([buf[40], buf[41]]), 210);
        assert_eq!(u16::from_le_bytes([buf[42], buf[43]]), 0x29B1);

        assert_eq!(StateFrame::decode(&buf), Some(frame));
        assert_eq!(StateFrame::decode(&buf[..43]), None);
        buf[0] = b'X';
        assert_eq!(StateFrame::decode(&buf), None);
        buf[0] = b'T';
        buf[2] = 2;
        assert_eq!(StateFrame::decode(&buf), None);
    }

    #[test]
    fn bulk_req_and_chunk_round_trip() {
        let req = BulkReq {
            req_id: 7,
            kind: BULK_KIND_PROG_JSON,
            arg: 0x0102,
        };
        let raw = req.encode();
        assert_eq!(raw, [7, 2, 0x02, 0x01]);
        assert_eq!(BulkReq::parse(&raw), Some(req));
        assert_eq!(BulkReq::parse(&[7, 0, 0, 0]), None);
        assert_eq!(BulkReq::parse(&[7, 2, 0]), None);

        let mut out = [0u8; 32];
        let n = encode_bulk_chunk(7, 3, true, b"{\"ok\":true}", &mut out).unwrap();
        assert_eq!(n, 15);
        let parsed = BulkChunk::parse(&out[..n]).unwrap();
        assert_eq!(parsed.req_id, 7);
        assert_eq!(parsed.chunk_idx, 3);
        assert!(parsed.eof);
        assert_eq!(parsed.payload, b"{\"ok\":true}");

        // Buffer too small
        assert_eq!(encode_bulk_chunk(7, 0, false, b"hello", &mut out[..8]), None);
        assert_eq!(BulkChunk::parse(&[1, 2, 3]), None);
    }

    #[test]
    fn ota_ctrl_and_data_round_trip() {
        let status = OtaCtrlRead {
            state: OTA_STATE_RECEIVING,
            refusal: ATT_OK,
            slot: 1,
            confirmed: 1,
            received: 8192,
            nonce: [0x99; 16],
        };
        let mut sbuf = [0u8; OTA_CTRL_READ_LEN];
        status.encode(&mut sbuf);
        assert_eq!(OtaCtrlRead::decode(&sbuf), Some(status));
        assert_eq!(OtaCtrlRead::decode(&sbuf[..23]), None);

        let mut cbuf = [0u8; 80];
        let cmds = [
            OtaCtrlCmd::Begin {
                total_size: 1_234_567,
                image_sha256: [0xAA; 32],
                hmac: [0xBB; 32],
            },
            OtaCtrlCmd::SyncWindow {
                offset: 4096,
                win_len: 0,
                win_crc32: 0xCBF4_3926,
            },
            OtaCtrlCmd::SyncWindow {
                offset: 8192,
                win_len: 512,
                win_crc32: 0x1234_5678,
            },
            OtaCtrlCmd::Commit,
            OtaCtrlCmd::Abort,
        ];
        for cmd in cmds {
            let n = cmd.encode(&mut cbuf).unwrap();
            assert_eq!(OtaCtrlCmd::parse(&cbuf[..n]), Some(cmd));
        }
        assert_eq!(OtaCtrlCmd::parse(&[]), None);
        assert_eq!(OtaCtrlCmd::parse(&[0x05]), None);
        assert_eq!(OtaCtrlCmd::parse(&[OTA_OP_COMMIT, 0]), None);

        let ack = OtaCtrlAck {
            ack_op: OTA_ACK_SYNC_WINDOW,
            status: ATT_OK,
            received: 12_288,
        };
        assert_eq!(OtaCtrlAck::decode(&ack.encode()), Some(ack));
        assert_eq!(OtaCtrlAck::decode(&[0; 5]), None);

        let chunk = OtaDataChunk {
            win_rel_offset: 240,
            data: &[0x5A; 240],
        };
        let mut dbuf = [0u8; 244];
        let n = chunk.encode(&mut dbuf).unwrap();
        assert_eq!(n, 242);
        assert_eq!(OtaDataChunk::parse(&dbuf[..n]), Some(chunk));

        // Reject empty payload, oversize payload, and offset+len > 4096.
        assert_eq!(OtaDataChunk::parse(&[0, 0]), None);
        assert_eq!(OtaDataChunk::parse(&[0xF0, 0x0F, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17]), None);
    }

    #[test]
    fn parsers_never_panic_on_fuzzed_inputs() {
        // Deterministic xorshift64 fuzzing across all parsers.
        let mut seed: u64 = 0x5452_4459_2026_0001;
        let mut next_u8 = || -> u8 {
            seed ^= seed << 13;
            seed ^= seed >> 7;
            seed ^= seed << 17;
            (seed & 0xFF) as u8
        };

        let mut buf = [0u8; 128];
        for len in 0..=128usize {
            for _ in 0..16 {
                for b in &mut buf[..len] {
                    *b = next_u8();
                }
                let slice = &buf[..len];
                let _ = StopPauseCmd::parse(slice);
                let _ = ControlCmd::parse(slice);
                let _ = parse_packed_interval(slice);
                let _ = StateFrame::decode(slice);
                let _ = BulkReq::parse(slice);
                let _ = BulkChunk::parse(slice);
                let _ = OtaCtrlRead::decode(slice);
                let _ = OtaCtrlCmd::parse(slice);
                let _ = OtaCtrlAck::decode(slice);
                let _ = OtaDataChunk::parse(slice);
            }
        }
    }
}
