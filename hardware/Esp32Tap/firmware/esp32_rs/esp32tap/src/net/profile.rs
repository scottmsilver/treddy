//! Profiles: up to [`MAX_PROFILES`] of them, a session-only guest, and the
//! `profile_changed` frame that tells every open client when who is running
//! changes.
//!
//! # NVS, not a fourth record set
//!
//! A profile is ~70 bytes, there are four of them, and they are read on the
//! boot path before the store is mounted (`weight_grams` feeds the calorie
//! accumulator from the first tick). NVS is already initialised for the TLS
//! identity, already does wear levelling and atomic commits, and this reuses
//! its helpers. Key names (plan H15's table for the `net::tls::nvs_open_rw`
//! namespace): `profile` is slot 0 — the key the single-profile build always
//! used, so a device upgraded in the field keeps its profile as profile 0 and
//! all its existing records (tagged 0) stay its — `profile1`..`profile3` are
//! the other slots, and `profact` is the persisted active slot.
//!
//! # Which profile a record belongs to
//!
//! Every record carries a profile byte (`program_core::record`) and
//! `net::store` filters every list and lookup to the ACTIVE profile, set here
//! through `store::set_active`. Ids on the wire are `local` (slot 0, the id the
//! single-profile build used) and `p1`..`p3`. An id that names no live profile
//! is a 404, exactly as on the Pi.
//!
//! # Guest: session-only, convertible
//!
//! Guest mode tags what it records with `record::GUEST`. It is NOT persisted:
//! the active slot in NVS is untouched, guest records are removed at the next
//! mount, and a reboot returns to the profile that was selected before. Guest
//! data survives within the session only for one reason, and it is the Pi's:
//! `POST /api/profile/guest/convert` creates a real profile from the request
//! (the app sends the name, colour, initials and weight) and hands the guest
//! records to it.
//!
//! Switching profile, or entering guest, is refused with 409 while a program
//! runs or the belt moves: the run record being written belongs to whoever
//! started it.
//!
//! # `profile_changed`
//!
//! `{"type":"profile_changed","profile":{..}|null,"guest_mode":bool}`, sent to
//! every open `/ws` when the active profile changes (select, guest, convert) or
//! the active profile is edited. `profile` is null in guest mode, a shape the
//! app already decodes (`ProfileChangedMessage`). It is an EVENT, not state: a
//! client that connects later reads `GET /api/profile/active`.
//!
//! # Still no avatars
//!
//! The Pi stores avatars as BLOBs up to 1 MB with no image pipeline, codec or
//! flash budget for that here, so the avatar endpoints answer
//! `200 {"ok":false,"error":"…"}` — a sentence the app renders, where a status
//! code rendered as `HTTP 404 Not Found` on its first screen. `has_avatar` is
//! `false`, because `true` would be a promise nothing keeps.
//!
//! # `/api/user` is the SAME profile, and it has to be routed
//!
//! `GET`/`PUT /api/user` are how the app's Settings sheet reads and writes
//! weight — `SettingsSheet.kt` opens with `api.getUser()` inside a
//! `runCatching`, so a 404 was SWALLOWED and both fields rendered EMPTY, and
//! saving went to `api.updateUser(...)`, also 404, also swallowed, so the edit
//! silently did nothing. The app's only other writer, `updateProfile`, is
//! constructed at exactly two sites and neither carries a weight. The
//! consequence was not cosmetic: `weight_grams()` feeds the ACSM accumulator in
//! `net::session` for every run, so every stored calorie figure was computed
//! for 154 lb with no path in the unchanged app to correct it.
//!
//! ITS NUMBERS ARE INTEGERS, unlike `/api/profiles`. `UserProfile` declares
//! `weight_lbs: Int` and `vest_lbs: Int` with NO lenient serializer, so
//! `154.0` fails to decode there — while `Profile` declares them `Double` with
//! `LenientDoubleSerializer`, which is why that shape emits `154.0`. Two
//! endpoints, two types, both the Pi's.

use crate::net::api::{read_body_into, respond, respond_and_close};
use crate::net::records::extract_str;
use crate::net::store::{self, MAX_PROFILES};
use crate::net::tls;
use esp_idf_sys as sys;
use program_core::record;
use safety_core::FixedStr;
use std::sync::Mutex;

/// NVS keys, one per slot. Slot 0 keeps the single-profile build's key.
const KEYS: [&core::ffi::CStr; MAX_PROFILES] = [c"profile", c"profile1", c"profile2", c"profile3"];
/// The persisted active slot (one byte).
const ACTIVE_KEY: &core::ffi::CStr = c"profact";
const VERSION: u8 = 1;

/// `DEFAULT_WEIGHT_LBS` in `python/server.py`.
const DEFAULT_WEIGHT_LBS: u16 = 154;

/// The Pi's `profiles.name` limit. Was 24 here.
const MAX_NAME: usize = 50;
const MAX_COLOR: usize = 8;
const MAX_INITIALS: usize = 3;
/// `CreateProfileRequest.color`'s default on the Pi.
const DEFAULT_COLOR: &str = "#4A90D9";

/// Largest body the profile endpoints read: a 50-character name plus colour,
/// initials and weights is ~150 bytes, over the 128 the command endpoints use.
const BODY_BYTES: usize = 256;

/// One rendered response or frame. Four profiles of ~190 bytes each is the
/// largest (`GET /api/profiles`).
const OUT_BYTES: usize = 1024;

/// The stored profile. Every string is bounded; the app supplies all three.
///
/// `PartialEq` is load-bearing rather than derived out of habit: an NVS write
/// is an erase-class operation and both PUT endpoints are unauthenticated, so
/// a body that changes NOTHING must not spend flash endurance or park the
/// single HTTP worker on a write-commit-read-back. See `save_slot`.
#[derive(Clone, Copy, PartialEq, Eq)]
pub struct Profile {
    pub name: FixedStr<MAX_NAME>,
    pub color: FixedStr<MAX_COLOR>,
    pub initials: FixedStr<MAX_INITIALS>,
    /// Whole pounds, as `db.py` stores them (INTEGER columns). Emitted with a
    /// decimal point because the Kotlin model types them `Double`; its
    /// `LenientDoubleSerializer` would accept either, so this is the Pi's
    /// on-wire shape rather than a workaround.
    pub weight_lbs: u16,
    pub vest_lbs: u16,
}

impl Profile {
    const fn default_profile() -> Profile {
        Profile {
            name: FixedStr::new(),
            color: FixedStr::new(),
            initials: FixedStr::new(),
            weight_lbs: DEFAULT_WEIGHT_LBS,
            vest_lbs: 0,
        }
    }

    fn seeded() -> Profile {
        let mut p = Profile::default_profile();
        p.name = FixedStr::from_str_truncating("Runner");
        p.color = FixedStr::from_str_truncating("#d4c4a8");
        p.initials = FixedStr::from_str_truncating("R");
        p
    }

    /// Body mass for the ACSM calorie equation, in grams.
    ///
    /// `server.py::_user_weight_kg` — `weight_lbs + vest_lbs`, converted. This
    /// is the one place the profile is load-bearing rather than cosmetic: a
    /// rename that did not persist would be a nuisance, but a weight that did
    /// not persist would silently mis-count every run after a reboot.
    pub fn weight_grams(&self) -> u64 {
        let lbs = self.weight_lbs as u64 + self.vest_lbs as u64;
        lbs * 45359 / 100
    }
}

/// The first letter of `name`, upper-cased: `name[0].upper()`. Empty when it
/// does not fit [`MAX_INITIALS`] bytes (a rare four-byte code point), which the
/// callers treat as "keep what was there".
fn initials_of(name: &str) -> FixedStr<MAX_INITIALS> {
    let mut out: FixedStr<MAX_INITIALS> = FixedStr::new();
    if let Some(c) = name.chars().next() {
        let up = c.to_uppercase().next().unwrap_or(c);
        let mut buf = [0u8; 4];
        let t = up.encode_utf8(&mut buf);
        if t.len() <= MAX_INITIALS {
            out.push_str(t);
        }
    }
    out
}

impl Profile {
    fn guest() -> Profile {
        let mut p = Profile::default_profile();
        p.name = FixedStr::from_str_truncating("Guest");
        p.color = FixedStr::from_str_truncating("#9a9a9a");
        p.initials = FixedStr::from_str_truncating("G");
        p
    }
}

/// Everything the profile tier holds in RAM.
struct State {
    slots: [Option<Profile>; MAX_PROFILES],
    /// The persisted selection; survives a reboot.
    active: usize,
    /// Session-only: set by `/api/profile/guest`, never persisted.
    guest: bool,
    guest_profile: Profile,
}

impl State {
    const fn new() -> State {
        State {
            slots: [None; MAX_PROFILES],
            active: 0,
            guest: false,
            guest_profile: Profile::default_profile(),
        }
    }

    fn first_free(&self) -> Option<usize> {
        self.slots.iter().position(Option::is_none)
    }

    fn first_present(&self) -> Option<usize> {
        self.slots.iter().position(Option::is_some)
    }

    /// The profile in effect: the guest's, or the selected slot's.
    fn current(&self) -> Profile {
        if self.guest {
            return self.guest_profile;
        }
        self.slots[self.active].unwrap_or_else(Profile::seeded)
    }

    /// The store's view of who is active.
    fn store_view(&self) -> u8 {
        if self.guest {
            record::GUEST
        } else {
            self.active as u8
        }
    }
}

static STATE: Mutex<State> = Mutex::new(State::new());

/// `local` for slot 0 (the id the single-profile build used), `p1`..`p3`.
fn id_of(slot: usize) -> FixedStr<8> {
    let mut s: FixedStr<8> = FixedStr::new();
    if slot == 0 {
        s.push_str("local");
    } else {
        s.push_byte(b'p');
        s.push_i64(slot as i64);
    }
    s
}

/// The slot an id names, whether or not a profile lives there.
fn slot_of(id: &str) -> Option<usize> {
    if id == "local" {
        return Some(0);
    }
    let n = id.strip_prefix('p')?.parse::<usize>().ok()?;
    (1..MAX_PROFILES).contains(&n).then_some(n)
}

fn encode(p: &Profile, buf: &mut [u8]) -> Option<usize> {
    let mut n = 0usize;
    let mut put = |b: u8, n: &mut usize| -> Option<()> {
        *buf.get_mut(*n)? = b;
        *n += 1;
        Some(())
    };
    put(VERSION, &mut n)?;
    put((p.weight_lbs & 0xff) as u8, &mut n)?;
    put((p.weight_lbs >> 8) as u8, &mut n)?;
    put((p.vest_lbs & 0xff) as u8, &mut n)?;
    put((p.vest_lbs >> 8) as u8, &mut n)?;
    for s in [p.name.as_bytes(), p.color.as_bytes(), p.initials.as_bytes()] {
        put(s.len() as u8, &mut n)?;
        for &c in s {
            put(c, &mut n)?;
        }
    }
    Some(n)
}

fn decode(b: &[u8]) -> Option<Profile> {
    let mut i = 0usize;
    let next = |i: &mut usize| -> Option<u8> {
        let v = *b.get(*i)?;
        *i += 1;
        Some(v)
    };
    if next(&mut i)? != VERSION {
        return None;
    }
    let mut p = Profile::default_profile();
    p.weight_lbs = next(&mut i)? as u16 | ((next(&mut i)? as u16) << 8);
    p.vest_lbs = next(&mut i)? as u16 | ((next(&mut i)? as u16) << 8);
    for field in 0..3 {
        let len = next(&mut i)? as usize;
        if i + len > b.len() {
            return None;
        }
        for k in 0..len {
            let c = b[i + k];
            match field {
                0 => p.name.push_byte(c),
                1 => p.color.push_byte(c),
                _ => p.initials.push_byte(c),
            }
        }
        i += len;
    }
    Some(p)
}

// ---------------------------------------------------------------------------
// NVS.
// ---------------------------------------------------------------------------

/// Write `data` under `key`, commit, and READ IT BACK. A write that cannot be
/// read back is a profile the user will find missing after the next reboot.
fn nvs_put(key: &core::ffi::CStr, data: &[u8]) -> bool {
    let mut h: sys::nvs_handle_t = 0;
    if tls::nvs_open_rw(&mut h) != sys::ESP_OK {
        return false;
    }
    let mut ok = tls::nvs_write(h, key, data) == sys::ESP_OK;
    if ok {
        ok = tls::nvs_commit(h) == sys::ESP_OK;
    }
    let mut back = [0u8; 128];
    if ok {
        ok = matches!(tls::nvs_read(h, key, &mut back), Some(m) if back[..m] == *data);
    }
    tls::nvs_close(h);
    ok
}

fn persist_slot(slot: usize, p: &Profile) -> bool {
    let mut buf = [0u8; 128];
    match encode(p, &mut buf) {
        Some(n) => nvs_put(KEYS[slot], &buf[..n]),
        None => false,
    }
}

fn persist_active(slot: usize) -> bool {
    nvs_put(ACTIVE_KEY, &[slot as u8])
}

/// A deleted profile's key holds one byte that is not a profile (`decode`
/// refuses it), rather than being erased: `net::tls` exposes no erase, and a
/// tombstone is read back the same way a missing key is.
fn persist_tombstone(slot: usize) -> bool {
    nvs_put(KEYS[slot], &[0])
}

/// Load every profile from NVS, or seed the built-in one. Call once at boot.
pub fn load() {
    let mut st = State::new();
    let mut h: sys::nvs_handle_t = 0;
    if tls::nvs_open_rw(&mut h) == sys::ESP_OK {
        let mut buf = [0u8; 128];
        for slot in 0..MAX_PROFILES {
            if let Some(n) = tls::nvs_read(h, KEYS[slot], &mut buf) {
                st.slots[slot] = decode(&buf[..n]);
            }
        }
        let mut a = [0u8; 1];
        if tls::nvs_read(h, ACTIVE_KEY, &mut a) == Some(1) {
            st.active = a[0] as usize;
        }
        tls::nvs_close(h);
    }
    // First boot, or nothing readable: the one profile every build has had.
    if st.first_present().is_none() {
        st.slots[0] = Some(Profile::seeded());
        // DURABLE, not RAM-only: once a second profile is persisted, a slot 0
        // that exists only in memory would vanish at the next boot (and with
        // it every record tagged 0, the legacy ones included).
        let _ = persist_slot(0, &Profile::seeded());
    }
    if st.active >= MAX_PROFILES || st.slots[st.active].is_none() {
        st.active = st.first_present().unwrap_or(0);
    }
    store::set_active(st.store_view());
    *crate::context::lock(&STATE) = st;
}

/// Whether profile slot `slot` exists on this device (restore's target check).
pub fn exists(slot: u8) -> bool {
    let st = crate::context::lock(&STATE);
    (slot as usize) < MAX_PROFILES && st.slots[slot as usize].is_some()
}

/// The profile in effect (the guest's in guest mode). `weight_grams` feeds the
/// calorie accumulator.
pub fn current() -> Profile {
    crate::context::lock(&STATE).current()
}

// ---------------------------------------------------------------------------
// Rendering.
// ---------------------------------------------------------------------------

struct Buf {
    b: [u8; OUT_BYTES],
    n: usize,
}

impl Buf {
    fn new() -> Buf {
        Buf {
            b: [0u8; OUT_BYTES],
            n: 0,
        }
    }

    fn bytes(&self) -> &[u8] {
        &self.b[..self.n]
    }
}

impl core::fmt::Write for Buf {
    fn write_str(&mut self, s: &str) -> core::fmt::Result {
        let x = s.as_bytes();
        if self.n + x.len() > OUT_BYTES {
            return Err(core::fmt::Error);
        }
        self.b[self.n..self.n + x.len()].copy_from_slice(x);
        self.n += x.len();
        Ok(())
    }
}

/// One profile as `Profile` decodes it. The numbers carry a decimal point
/// because that model types them `Double`.
fn write_profile(b: &mut Buf, id: &str, p: &Profile) {
    use core::fmt::Write;
    let _ = write!(
        b,
        concat!(
            r#"{{"id":"{}","name":"{}","color":"{}","initials":"{}","#,
            r#""weight_lbs":{}.0,"vest_lbs":{}.0,"has_avatar":false}}"#
        ),
        id,
        p.name.as_str(),
        p.color.as_str(),
        p.initials.as_str(),
        p.weight_lbs,
        p.vest_lbs,
    );
}

/// The active profile's object, or `null` in guest mode.
fn write_active(b: &mut Buf, st: &State) {
    use core::fmt::Write;
    if st.guest {
        let _ = b.write_str("null");
    } else {
        write_profile(b, id_of(st.active).as_str(), &st.current());
    }
}

/// The latest `profile_changed` frame and its generation (bd wxcs): an EVENT
/// each open `/ws` is owed until a push actually reaches it
/// (`WsLiveness::wants`), so a client the push skips that tick (its send
/// buffer full) still gets it. Only the latest is kept: it carries the whole
/// current answer, so an older one is never needed. Heap, one frame.
static PENDING: Mutex<(u32, Vec<u8>)> = Mutex::new((0, Vec::new()));

/// The current `profile_changed` generation (0: none yet). Any task.
pub fn generation() -> u32 {
    crate::context::lock(&PENDING).0
}

/// The latest `profile_changed` frame, if it is generation `gen`.
///
/// FALLIBLE (codex, bd xv60): it runs on the `/ws` push, when the heap is
/// lowest, and a failed Rust allocation aborts the board. Short of heap it
/// returns `None`; the event stays owed and goes on a later tick.
pub fn pending_event(gen: u32) -> Option<Vec<u8>> {
    let p = crate::context::lock(&PENDING);
    if p.0 != gen || gen == 0 {
        return None;
    }
    let mut v = Vec::new();
    v.try_reserve_exact(p.1.len()).ok()?;
    v.extend_from_slice(&p.1);
    Some(v)
}

/// Tell every open `/ws` who is active now: render the frame, make it the
/// pending event, and ask for a push (`net::session::push_frames` carries it).
fn announce() {
    use core::fmt::Write;
    let mut b = Buf::new();
    let guest = {
        let st = crate::context::lock(&STATE);
        let _ = b.write_str(r#"{"type":"profile_changed","profile":"#);
        write_active(&mut b, &st);
        st.guest
    };
    let _ = write!(b, r#","guest_mode":{guest}}}"#);
    {
        let mut p = crate::context::lock(&PENDING);
        p.0 = p.0.wrapping_add(1).max(1);
        p.1.clear();
        p.1.extend_from_slice(b.bytes());
    }
    crate::net::ws::request_push();
}

// ---------------------------------------------------------------------------
// Handlers.
// ---------------------------------------------------------------------------

const NOT_FOUND: &[u8] = br#"{"ok":false,"error":"Not found"}"#;

fn busy_refusal(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    respond(
        req,
        c"409 Conflict",
        br#"{"ok":false,"error":"Cannot switch profiles during active session"}"#,
    )
}

/// Whether a workout is in progress: a program running, or the belt moving.
/// Program lock first, then the safety lock (the firmware's one lock order),
/// each released before the next is taken.
fn session_busy() -> bool {
    if crate::context::lock(&crate::CTX.program).running() {
        return true;
    }
    crate::context::lock(&crate::CTX.guarded)
        .controller
        .speed_tenths()
        .get()
        != 0
}

fn render_list() -> Buf {
    use core::fmt::Write;
    let mut b = Buf::new();
    let st = crate::context::lock(&STATE);
    let _ = b.write_char('[');
    let mut first = true;
    for (slot, p) in st.slots.iter().enumerate() {
        if let Some(p) = p {
            if !first {
                let _ = b.write_char(',');
            }
            first = false;
            write_profile(&mut b, id_of(slot).as_str(), p);
        }
    }
    let _ = b.write_char(']');
    b
}

/// GET /api/profiles.
///
/// SAFETY: `req` is live for the call; nothing derived from it is retained.
unsafe extern "C" fn list_handler(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    list_impl(req)
}

fn list_impl(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    if crate::net::api::reject_unexpected_body(req) {
        return sys::ESP_OK;
    }
    let b = render_list();
    respond(req, c"200 OK", b.bytes())
}

/// GET /api/profile/active.
///
/// SAFETY: `req` is live for the call; nothing derived from it is retained.
unsafe extern "C" fn active_handler(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    active_impl(req)
}

fn active_impl(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    use core::fmt::Write;
    if crate::net::api::reject_unexpected_body(req) {
        return sys::ESP_OK;
    }
    let mut b = Buf::new();
    let guest = {
        let st = crate::context::lock(&STATE);
        let _ = b.write_str(r#"{"profile":"#);
        write_active(&mut b, &st);
        st.guest
    };
    let _ = write!(b, r#","guest_mode":{guest}}}"#);
    respond(req, c"200 OK", b.bytes())
}

/// POST /api/profile/select — `{"id": …}`.
///
/// SAFETY: `req` is live for the call; nothing derived from it is retained.
unsafe extern "C" fn select_handler(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    select_impl(req)
}

fn select_impl(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    use core::fmt::Write;
    let mut body = [0u8; BODY_BYTES];
    let Some(n) = read_body_into(req, &mut body) else {
        return sys::ESP_OK;
    };
    let mut id: FixedStr<8> = FixedStr::new();
    let slot = extract_str(&body[..n], "id", &mut id)
        .then(|| slot_of(id.as_str()))
        .flatten()
        .filter(|&s| crate::context::lock(&STATE).slots[s].is_some());
    let Some(slot) = slot else {
        return respond(
            req,
            c"404 Not Found",
            br#"{"ok":false,"error":"Profile not found"}"#,
        );
    };
    if session_busy() {
        return busy_refusal(req);
    }
    // Durable BEFORE live: a selection that cannot be persisted is refused
    // whole, so the device never runs as a user it will not remember.
    if !persist_active(slot) {
        return respond(
            req,
            c"500 Internal Server Error",
            br#"{"ok":false,"error":"selection could not be persisted"}"#,
        );
    }
    {
        let mut st = crate::context::lock(&STATE);
        st.active = slot;
        st.guest = false;
        store::set_active(st.store_view());
    }
    announce();
    let mut b = Buf::new();
    let _ = b.write_str(r#"{"ok":true,"guest_mode":false,"profile":"#);
    write_active(&mut b, &crate::context::lock(&STATE));
    let _ = b.write_char('}');
    respond(req, c"200 OK", b.bytes())
}

/// POST /api/profile/guest.
///
/// SAFETY: `req` is live for the call; nothing derived from it is retained.
unsafe extern "C" fn guest_handler(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    guest_impl(req)
}

fn guest_impl(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    if crate::net::api::reject_unexpected_body(req) {
        return sys::ESP_OK;
    }
    if session_busy() {
        return respond(
            req,
            c"409 Conflict",
            br#"{"ok":false,"error":"Cannot switch during active session"}"#,
        );
    }
    {
        let mut st = crate::context::lock(&STATE);
        st.guest = true;
        st.guest_profile = Profile::guest();
        store::set_active(st.store_view());
    }
    announce();
    respond(req, c"200 OK", br#"{"ok":true,"guest_mode":true}"#)
}

/// What a create or convert request asks for. Name is required; the rest
/// default as the Pi's `CreateProfileRequest` does.
fn parse_new(body: &[u8]) -> Option<Profile> {
    let mut name: FixedStr<MAX_NAME> = FixedStr::new();
    if !extract_str(body, "name", &mut name) || name.is_empty() {
        return None;
    }
    let mut p = Profile::default_profile();
    p.name = name;
    let mut color: FixedStr<MAX_COLOR> = FixedStr::new();
    p.color = if extract_str(body, "color", &mut color) && !color.is_empty() {
        color
    } else {
        FixedStr::from_str_truncating(DEFAULT_COLOR)
    };
    let mut initials: FixedStr<MAX_INITIALS> = FixedStr::new();
    p.initials = if extract_str(body, "initials", &mut initials) && !initials.is_empty() {
        initials
    } else {
        initials_of(p.name.as_str())
    };
    if let Some(v) = crate::net::api::parse_key_hundredths(body, b"weight_lbs") {
        p.weight_lbs = (v / 100).clamp(0, 500) as u16;
    }
    if let Some(v) = crate::net::api::parse_key_hundredths(body, b"vest_lbs") {
        p.vest_lbs = (v / 100).clamp(0, 500) as u16;
    }
    Some(p)
}

const FULL: &[u8] =
    br#"{"ok":false,"error":"This treadmill holds 4 profiles; delete one to add another"}"#;
const NAME_REQUIRED: &[u8] = br#"{"ok":false,"error":"name is required"}"#;

/// Install `p` in the first free slot and make it durable. `None` when every
/// slot is taken or NVS refused the write.
fn add_profile(p: &Profile) -> Result<usize, &'static [u8]> {
    let slot = {
        let st = crate::context::lock(&STATE);
        st.first_free()
    };
    let Some(slot) = slot else {
        return Err(FULL);
    };
    // A free slot must own no records: sweep leftovers of an interrupted delete.
    store::with(|st| st.purge_profile(slot as u8));
    if !persist_slot(slot, p) {
        return Err(br#"{"ok":false,"error":"profile could not be persisted"}"#);
    }
    crate::context::lock(&STATE).slots[slot] = Some(*p);
    Ok(slot)
}

/// POST /api/profiles — `{"name": …, "color"?, "initials"?, "weight_lbs"?}`.
/// Answers the new profile itself: the app types the reply `Profile`.
///
/// SAFETY: `req` is live for the call; nothing derived from it is retained.
unsafe extern "C" fn create_handler(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    create_impl(req)
}

fn create_impl(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    let mut body = [0u8; BODY_BYTES];
    let Some(n) = read_body_into(req, &mut body) else {
        return sys::ESP_OK;
    };
    let Some(p) = parse_new(&body[..n]) else {
        return respond(req, c"400 Bad Request", NAME_REQUIRED);
    };
    match add_profile(&p) {
        Ok(slot) => {
            let mut b = Buf::new();
            write_profile(&mut b, id_of(slot).as_str(), &p);
            respond(req, c"200 OK", b.bytes())
        }
        Err(e) => respond(req, c"409 Conflict", e),
    }
}

/// POST /api/profile/guest/convert — same body as create. Makes a real profile
/// from the request, hands it the guest's records, and selects it.
///
/// SAFETY: `req` is live for the call; nothing derived from it is retained.
unsafe extern "C" fn convert_handler(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    convert_impl(req)
}

fn convert_impl(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    let mut body = [0u8; BODY_BYTES];
    let Some(n) = read_body_into(req, &mut body) else {
        return sys::ESP_OK;
    };
    if !crate::context::lock(&STATE).guest {
        return respond(
            req,
            c"409 Conflict",
            br#"{"ok":false,"error":"Not in guest mode"}"#,
        );
    }
    if session_busy() {
        return busy_refusal(req);
    }
    let Some(p) = parse_new(&body[..n]) else {
        return respond(req, c"400 Bad Request", NAME_REQUIRED);
    };
    // Order matters for a power cut: the profile is durable BEFORE any record
    // is handed to it, so an interrupted conversion can lose guest records
    // (session-only by definition) but can never leave records owned by a
    // profile that does not exist.
    let slot = match add_profile(&p) {
        Ok(s) => s,
        Err(e) => return respond(req, c"409 Conflict", e),
    };
    if let Ok(mut lease) = reqbudget::admit(reqbudget::SLOT_BYTES) {
        store::with(|st| st.retag_guest(slot as u8, lease.buf()));
    }
    {
        let mut st = crate::context::lock(&STATE);
        st.active = slot;
        st.guest = false;
        store::set_active(st.store_view());
    }
    let _ = persist_active(slot);
    announce();
    let mut b = Buf::new();
    write_profile(&mut b, id_of(slot).as_str(), &p);
    respond(req, c"200 OK", b.bytes())
}

/// PUT /api/profiles/{id}.
///
/// SAFETY: `req` is live for the call, and its `uri` is a NUL-terminated
/// inline array that outlives this handler's use of it.
unsafe extern "C" fn update_handler(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    let uri = core::ffi::CStr::from_ptr((*req).uri.as_ptr());
    update_impl(req, uri.to_str().unwrap_or(""))
}

/// The slot a `/api/profiles/{id}[/…]` path names, if a profile lives there.
fn slot_in_path(uri: &str) -> Option<usize> {
    let id = uri
        .strip_prefix("/api/profiles/")
        .unwrap_or("");
    // Exactly `/api/profiles/{id}`: a longer path is some other route's, and
    // must not edit or delete the profile its prefix names.
    slot_of(id).filter(|&s| crate::context::lock(&STATE).slots[s].is_some())
}

fn update_impl(req: *mut sys::httpd_req_t, uri: &str) -> sys::esp_err_t {
    let Some(slot) = slot_in_path(uri) else {
        return respond_and_close(req, c"404 Not Found", NOT_FOUND);
    };
    let mut body = [0u8; BODY_BYTES];
    let Some(n) = read_body_into(req, &mut body) else {
        return sys::ESP_OK;
    };
    let body = &body[..n];

    let Some(mut p) = crate::context::lock(&STATE).slots[slot] else {
        return respond_and_close(req, c"404 Not Found", NOT_FOUND);
    };
    let mut name: FixedStr<MAX_NAME> = FixedStr::new();
    let renamed = extract_str(body, "name", &mut name) && !name.is_empty();
    if renamed {
        p.name = name;
    }
    let mut color: FixedStr<MAX_COLOR> = FixedStr::new();
    if extract_str(body, "color", &mut color) && !color.is_empty() {
        p.color = color;
    }
    let mut initials: FixedStr<MAX_INITIALS> = FixedStr::new();
    // GUARDED LIKE THE OTHER TWO. Without `!is_empty()` a body carrying
    // `{"initials":""}` CLEARED the initials and persisted the blank to NVS,
    // where every profile endpoint then re-emitted it — and the app's avatar
    // fallback renders from initials.
    if extract_str(body, "initials", &mut initials) && !initials.is_empty() {
        p.initials = initials;
    } else if renamed {
        // A rename that names no initials re-derives them from the new name,
        // as `server.py` does, so the avatar fallback does not keep showing the
        // old name's letter.
        let derived = initials_of(p.name.as_str());
        if !derived.is_empty() {
            p.initials = derived;
        }
    }
    // `Field(ge=0, le=500)` on the Pi. Clamped rather than refused: the app has
    // no client-side bound, and a refusal would lose a rename that came in the
    // same request.
    if let Some(v) = crate::net::api::parse_key_hundredths(body, b"weight_lbs") {
        p.weight_lbs = (v / 100).clamp(0, 500) as u16;
    }
    if let Some(v) = crate::net::api::parse_key_hundredths(body, b"vest_lbs") {
        p.vest_lbs = (v / 100).clamp(0, 500) as u16;
    }

    if !save_slot(slot, &p) {
        return respond(
            req,
            c"500 Internal Server Error",
            br#"{"ok":false,"error":"profile could not be persisted"}"#,
        );
    }
    use core::fmt::Write;
    let mut b = Buf::new();
    let _ = b.write_str(r#"{"ok":true,"profile":"#);
    write_profile(&mut b, id_of(slot).as_str(), &p);
    let _ = b.write_char('}');
    respond(req, c"200 OK", b.bytes())
}

/// Store `p` into `slot` and make it durable — but ONLY if it changed. An NVS
/// write is an erase-class operation and the PUT endpoints are unauthenticated,
/// so a body that changes nothing must not spend flash endurance or park the
/// single HTTP worker on a write-commit-read-back. Tells the clients when the
/// edited profile is the one in effect.
fn save_slot(slot: usize, p: &Profile) -> bool {
    let (changed, live) = {
        let st = crate::context::lock(&STATE);
        (st.slots[slot] != Some(*p), !st.guest && st.active == slot)
    };
    if !changed {
        return true;
    }
    // Durable first, so a failed write leaves RAM unchanged and a retry of the
    // same edit tries the write again rather than reporting success.
    if !persist_slot(slot, p) {
        return false;
    }
    crate::context::lock(&STATE).slots[slot] = Some(*p);
    if live {
        announce();
    }
    true
}

/// DELETE /api/profiles/{id}, and the avatar routes that share its pattern.
///
/// SAFETY: `req` is live for the call, and its `uri` is a NUL-terminated
/// inline array that outlives this handler's use of it.
unsafe extern "C" fn delete_handler(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    let uri = core::ffi::CStr::from_ptr((*req).uri.as_ptr());
    delete_impl(req, uri.to_str().unwrap_or(""))
}

fn delete_impl(req: *mut sys::httpd_req_t, uri: &str) -> sys::esp_err_t {
    if uri.ends_with("/avatar") {
        return respond_and_close(
            req,
            c"200 OK",
            br#"{"ok":false,"error":"This treadmill does not store profile photos"}"#,
        );
    }
    let Some(slot) = slot_in_path(uri) else {
        return respond_and_close(req, c"404 Not Found", NOT_FOUND);
    };
    // The persisted selection cannot go, including while a guest is in front of
    // it: the device must always have a profile to return to.
    if crate::context::lock(&STATE).active == slot {
        return respond_and_close(
            req,
            c"200 OK",
            br#"{"ok":false,"error":"Cannot delete the active profile"}"#,
        );
    }
    // RECORDS FIRST, then the profile: a power cut between the two leaves an
    // empty profile (harmless) rather than a free slot whose records a new
    // profile would inherit.
    store::with(|st| st.purge_profile(slot as u8));
    if !persist_tombstone(slot) {
        return respond(
            req,
            c"500 Internal Server Error",
            br#"{"ok":false,"error":"profile could not be removed"}"#,
        );
    }
    crate::context::lock(&STATE).slots[slot] = None;
    respond(req, c"200 OK", br#"{"ok":true}"#)
}

/// POST /api/profiles/{id}/avatar.
///
/// SAFETY: `req` is live for the call; nothing derived from it is retained.
unsafe extern "C" fn avatar_handler(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    respond_and_close(
        req,
        c"200 OK",
        br#"{"ok":false,"error":"This treadmill does not store profile photos"}"#,
    )
}

// ---------------------------------------------------------------------------
// /api/user: the SAME profile, in the shape the Settings sheet decodes.
// ---------------------------------------------------------------------------

fn render_user() -> Buf {
    use core::fmt::Write;
    let p = current();
    let mut b = Buf::new();
    let _ = write!(
        b,
        r#"{{"id":"1","weight_lbs":{},"vest_lbs":{}}}"#,
        p.weight_lbs, p.vest_lbs
    );
    b
}

/// GET /api/user.
///
/// SAFETY: `req` is live for the call; nothing derived from it is retained.
unsafe extern "C" fn user_get_handler(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    user_get_impl(req)
}

fn user_get_impl(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    if crate::net::api::reject_unexpected_body(req) {
        return sys::ESP_OK;
    }
    let b = render_user();
    respond(req, c"200 OK", b.bytes())
}

/// PUT /api/user — weight and vest of whoever is active.
///
/// SAFETY: `req` is live for the call; nothing derived from it is retained.
unsafe extern "C" fn user_put_handler(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    user_put_impl(req)
}

fn user_put_impl(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    let mut body = [0u8; BODY_BYTES];
    let Some(n) = read_body_into(req, &mut body) else {
        return sys::ESP_OK;
    };
    let body = &body[..n];
    let mut p = current();
    if let Some(v) = crate::net::api::parse_key_hundredths(body, b"weight_lbs") {
        p.weight_lbs = (v / 100).clamp(0, 500) as u16;
    }
    if let Some(v) = crate::net::api::parse_key_hundredths(body, b"vest_lbs") {
        p.vest_lbs = (v / 100).clamp(0, 500) as u16;
    }
    let ok = {
        let guest = crate::context::lock(&STATE).guest;
        if guest {
            // The guest has no row to persist: its weight lasts the session.
            crate::context::lock(&STATE).guest_profile = p;
            true
        } else {
            let slot = crate::context::lock(&STATE).active;
            save_slot(slot, &p)
        }
    };
    if !ok {
        return respond(
            req,
            c"500 Internal Server Error",
            br#"{"ok":false,"error":"profile could not be persisted"}"#,
        );
    }
    let b = render_user();
    respond(req, c"200 OK", b.bytes())
}

/// Register every profile route on the already-started server.
pub fn register(handle: sys::httpd_handle_t) -> Result<(), sys::esp_err_t> {
    // SAFETY: the handler type is `unsafe` only because IDF's callback ABI is;
    // every handler below documents what it relies on, and each is a thin
    // wrapper that delegates to a safe function.
    type H = unsafe extern "C" fn(*mut sys::httpd_req_t) -> sys::esp_err_t;
    // EXACT ROUTES BEFORE WILDCARDS, as in `net::records`: IDF takes the first
    // match and `/api/profiles/*` matches anything beneath it.
    let routes: [(&core::ffi::CStr, u32, H); 11] = [
        (c"/api/profiles", sys::http_method_HTTP_GET, list_handler),
        (c"/api/profiles", sys::http_method_HTTP_POST, create_handler),
        (c"/api/profile/active", sys::http_method_HTTP_GET, active_handler),
        (c"/api/profile/select", sys::http_method_HTTP_POST, select_handler),
        (c"/api/profile/guest", sys::http_method_HTTP_POST, guest_handler),
        (c"/api/profile/guest/convert", sys::http_method_HTTP_POST, convert_handler),
        (c"/api/user", sys::http_method_HTTP_GET, user_get_handler),
        (c"/api/user", sys::http_method_HTTP_PUT, user_put_handler),
        (c"/api/profiles/*", sys::http_method_HTTP_PUT, update_handler),
        (c"/api/profiles/*", sys::http_method_HTTP_POST, avatar_handler),
        (c"/api/profiles/*", sys::http_method_HTTP_DELETE, delete_handler),
    ];
    for (path, method, handler) in routes {
        let uri = sys::httpd_uri_t {
            uri: path.as_ptr(),
            method,
            handler: Some(handler),
            user_ctx: core::ptr::null_mut(),
            is_websocket: false,
            handle_ws_control_frames: false,
            supported_subprotocol: core::ptr::null(),
        };
        let err = crate::net::http::register_uri(handle, &uri);
        if err != sys::ESP_OK {
            return Err(err);
        }
    }
    Ok(())
}
