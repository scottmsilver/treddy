//! The AI coach — the socket half. `coach_core` is the judgement half.
//!
//! # THE SHAPE OF THE CALL, AND WHY IT IS THIS SHAPE
//!
//! **IDF runs ONE httpd worker.** Every request this device answers — including
//! `POST /api/program/stop`, the Stop button, with the belt moving — is
//! serialised behind it. That is not a detail of this module; it is the fact
//! that has already produced two belt-availability defects in this firmware:
//! a peer that completed TCP and then went silent parked the worker for the
//! whole TLS handshake budget (10 s at the IDF default, measured: Stop went
//! from 0.25 s to 15.25 s), and a peer that dribbled a body one byte per half
//! second held it for 60 s and rising. `net::http`'s handshake budget and
//! `net::api::Deadline` are what those cost.
//!
//! **A Gemini call takes SECONDS.** Not milliseconds — seconds, dominated by
//! the model, not by us, and unbounded from this device's point of view. So
//! making that call from the httpd handler would be building the same denial
//! deliberately, and it would be the worst version of it yet: not an attacker
//! holding the worker, but the product's own headline feature holding it, on
//! every use, by design.
//!
//! **So the handler waits for nothing at all.** `POST /api/chat` does exactly
//! four things — admit through `reqbudget`, read a bounded body, drop the
//! message into a single-slot mailbox, and answer — and then it is done with
//! the worker. Occupancy is a memcpy. The round trip happens on
//! [`run`], a task of its own, and the answer is delivered two ways: pushed
//! down `/ws` as a `coach` frame the moment it lands, and readable at
//! `GET /api/chat` for a client that would rather poll.
//!
//! **A "bounded wait" in the handler was considered and rejected**, because it
//! only renames the problem. Any budget long enough to usually return the
//! answer (2 s? 5 s?) is a budget long enough to be a multi-second Stop outage
//! on every coach message; any budget short enough to be safe (250 ms) never
//! returns the answer anyway, so the client needs the async path regardless and
//! the wait bought nothing but the outage. There is no middle setting that is
//! both useful and safe, which is why there is no wait.
//!
//! `test_stop_stays_responsive_while_a_coach_call_is_in_flight` in
//! `tools/qemu_scenarios/test_coach.py` is the assertion, not this paragraph: a
//! stub endpoint holds the device's request open for 8 s while the scenario
//! drives `POST /api/program/stop` with a program running and the belt moving,
//! and requires Stop to complete within 2 s of its own baseline.
//!
//! WHAT THIS COSTS THE ANDROID APP, stated rather than left to be discovered.
//! `ChatResponse` decodes the 202 body without complaint (`text` and `actions`
//! have kotlinx defaults), so nothing crashes — and nothing is SHOWN either,
//! because the app does not yet handle the `coach` frame or poll
//! `GET /api/chat`. Bead precor-9_3x-lsx is that change; it is small, it is in
//! `TreadmillViewModel.handleMessage`, and it is a no-op against the Pi (which
//! answers 200 with the full body and never sends a coach frame), so one client
//! works with both machines.
//!
//! The SYMPTOM until it lands was worse than "nothing is shown", and that was
//! measured rather than reasoned: `ChatSheet.kt:56-57` is
//! `onToast(res.text.ifBlank { "No response" })`, so an empty `text` in the 202
//! made every coach message on this device toast the words "No response" — a
//! healthy device reading as a broken feature. [`PENDING_TEXT`] is why it now
//! reads as a slow one instead.
//!
//! The 429 for a SECOND message while one is in flight keeps its status, and
//! that is a decision. Retrofit throws on any non-2xx, so the crafted sentence
//! in its body never reaches the user — the app says "Error connecting to AI"
//! for a device that is working correctly, which is bead precor-9_3x-lsx's to
//! fix along with the frame. Answering 202 instead would be worse than the
//! wrong toast: it would tell the client the message was ACCEPTED and hand it
//! a turn number belonging to somebody else's message, so it would wait forever
//! for an answer to a question the device never took. A refusal that is honest
//! about being a refusal is the smaller of the two wrongs.
//!
//! # ONE MODEL CALL PER TURN, NOT THE PI'S THREE
//!
//! `server.py::_run_chat_core` loops up to three times: it executes the tool
//! calls, appends a `functionResponse` for each, and asks again so the model can
//! narrate what happened. This device makes ONE call (plus the generation call,
//! when a workout is asked for), and that is a deliberate divergence rather than
//! an unfinished port.
//!
//! Each extra round trip is SECONDS of latency on a device whose whole point is
//! that the answer arrives while you are still running, and it buys narration —
//! the RESULTS are already reported to the user directly, in the `result` string
//! of each action, rendered from the same `describe()` the model would have been
//! told. What is genuinely lost is the model's chance to react to a refusal
//! ("a workout is running, so I left the belt alone") within the same turn; the
//! user sees the sentence and can ask again, which is one message instead of
//! several seconds on every message.
//!
//! # THE VOICE SURFACE (Pi-parity WP-F)
//!
//! Four more routes, all on the same rule — the httpd worker waits for no
//! network call:
//!
//! * `GET /api/config` answers at once with the Live model, the voice, the
//!   tool declarations (`[{functionDeclarations:[...]}]`, the SAME constant
//!   the coach sends) and the coach's system prompt, plus an EPHEMERAL Live
//!   token the coach task minted beforehand. When none is fresh it answers
//!   `""` with `token_pending:true` and the coach mints one for the next
//!   fetch. The token is handed out once and never logged; the device key is
//!   never in that body.
//! * `POST /api/tool` is the Pi's `_exec_fn`: the body becomes the same
//!   `ToolCall` a model reply produces, goes through `tool::validate` (same
//!   clamps) and the same [`apply`] (motion via `route_motion` with the epoch
//!   fence, Stop via `drive_stop`). It is applied on the httpd worker, as the
//!   program endpoints are; only `generate_workout` is queued.
//! * `POST /api/voice/extract-intent` and `POST /api/program/generate` are
//!   QUEUED jobs, answered 202 with a `turn`, delivered like a chat answer.
//!   The extraction is asked in function-calling mode, so its answer goes
//!   through the same scanner, gate and apply path as a chat reply's.
//!
//! # THE COACH TASK IS NOT WDT-SUPERVISED, and that is deliberate
//!
//! Same argument as `ble::run`, for the same reason: the task watchdog's remedy
//! is a panic, which is a silent reboot, which drops the relay MID-RUN. Trading
//! a working treadmill for a stalled coach is the wrong trade every time. A
//! network call is exactly the kind of unbounded wait a 2 s watchdog cannot
//! coexist with, so the task is bounded by its own budgets instead —
//! [`HTTP_TIMEOUT_MS`] per socket operation and [`TURN_BUDGET`] over the whole
//! turn — and a turn that overruns is ABANDONED and reported, not rebooted
//! through. It is named in `tasks/mod.rs`'s matrix as an absence so the next
//! person does not "fix" it.
//!
//! It never holds the SAFETY or PROGRAM lock across a network call, which is
//! the part that matters: it takes `CTX.guarded` / `CTX.program` only to APPLY
//! an already-validated, already-clamped action, for microseconds, exactly as
//! the interval executor does. It DOES hold its own `WORK` lock across the
//! round trip — stated rather than glossed, because "holds no lock" would be
//! false. `WORK` is the coach's own history ring and turn copies (a job's big
//! buffers are on the heap, see `TurnMem`), and this task is the only code
//! that can name it, so nothing else can ever wait on it.
//!
//! # THE KEY IS A PER-DEVICE SECRET
//!
//! It lives in NVS, is written by `POST /api/coach/key`, and is never returned
//! by any endpoint, never logged, never put in an error message, and never
//! placed in a URL. `GET /api/coach` reports whether one is CONFIGURED and
//! nothing about what it is.
//!
//! **It is sent as a header, not a query parameter**, and that is a security
//! decision rather than a style one: `?key=...` lands in every proxy log, every
//! redirect `Location`, and every error body that echoes the request URL.
//!
//! **It is only ever sent to the pinned host.** The endpoint is configurable
//! ([`NVS_KEY_URL`]) because hard-coding a server URL is forbidden in this
//! project and because the QEMU scenarios need a stub they control — and a
//! configurable endpoint on an UNAUTHENTICATED LAN surface is an exfiltration
//! path: anyone could point the device at their own server and collect the key
//! on the next turn. So [`key_allowed`] sends the key only when the URL begins
//! with [`PINNED_PREFIX`]. A stub endpoint therefore never receives a key, and
//! there is no configuration in which one leaves the device to anywhere else.
//!
//! # TLS AND THE CA BUNDLE
//!
//! `crt_bundle_attach = esp_crt_bundle_attach`. The bundle is already enabled
//! in the generated sdkconfig by IDF's own defaults
//! (`CONFIG_MBEDTLS_CERTIFICATE_BUNDLE=y`,
//! `CONFIG_MBEDTLS_CERTIFICATE_BUNDLE_DEFAULT_FULL=y`), so nothing here changes
//! Kconfig — but referencing `esp_crt_bundle_attach` is what pulls the embedded
//! blob into the image. **MEASURED FLASH COST: 68,983 bytes** (the generated
//! `esp-idf/mbedtls/x509_crt_bundle`, the full Mozilla root store). That figure
//! is exact because it is a file on disk.
//!
//! The IMAGE delta is not attributed to this tier, and that is deliberate
//! rather than coy: the qemu-test image went from 1,143,152 to 1,295,952 bytes
//! of a 2,097,152-byte factory partition (54% -> 61%) across a window in which
//! the persistence tier ALSO swapped `recstore` for LittleFS, so the ~150 KB is
//! two changes and splitting it by eye would be a number nobody could
//! reproduce. What is certain: the bundle is 68,983 of it, and the partition
//! has ~800 KB spare. `..._DEFAULT_CMN` would cut the bundle to roughly a third and
//! is the obvious lever if the image ever gets tight; it is NOT taken now
//! because changing an sdkconfig key is gated by `check_sdkconfig.py` and
//! deserves its own deliberate act.
//!
//! # RESIDENT MEMORY IS CONSTANT
//!
//! `coach_core::resident_bytes()` plus this module's mailbox and reply slot.
//! Nothing here grows with conversation length, with the number of requests, or
//! with how large a model reply is: the request body is a fixed-size buffer (borrowed per job)
//! whose worst case is a compile-time assertion, the reply is streamed through
//! a [`CHUNK_BYTES`] buffer and never held whole, the conversation is a
//! 6-turn ring, and the published answer is two fixed strings.

use crate::context::lock;
use crate::control::{self, LeaseKind};
use crate::net::api::{parse_key_str, read_body_into, respond};
use crate::net::program::{
    drive, drive_stop, pause_transaction, resume_transaction, route_motion, start_transaction,
    MotionOrigin, MotionReject, PauseOutcome,
};
use crate::{logi, logw};
use coach_core::hist::Role;
use coach_core::scan::ReplyScanner;
use coach_core::tool::{describe, validate, Action};
use coach_core::{req, salvage, History};
use esp_idf_sys as sys;
use safety_core::units::Micros;
use safety_core::FixedStr;
use std::sync::Mutex;

// ---------------------------------------------------------------------------
// Budgets. Every one of them bounds a wait that is NOT on the httpd worker.
// ---------------------------------------------------------------------------

/// Per-socket-operation timeout handed to `esp_http_client`.
const HTTP_TIMEOUT_MS: i32 = 15_000;

/// How long ONE turn may take, end to end, including the generation call.
///
/// A ceiling on the whole thing rather than on each piece: `timeout_ms` bounds
/// an individual read, and a server that answers one byte every 14 s satisfies
/// it forever. Nothing bad happens to the belt when this expires — the coach
/// task is not the belt — but a turn that never finishes would leave the
/// mailbox busy and every later message refused, which to the user is a coach
/// that stopped working with no explanation.
///
/// IT IS CHECKED AT EVERY SOCKET STEP, not only in the read loop, and that
/// correction matters because this file's value is the bounds it states.
/// `esp_http_client_open` (DNS + TCP + TLS), the write loop and
/// `fetch_headers` are each bounded only by [`HTTP_TIMEOUT_MS`], and a turn
/// makes TWO full round trips when a workout is generated — so a budget
/// enforced only on reads described 45 s and permitted roughly 2 x (15+15+15)
/// plus reads. `POST /api/chat` answering 429 for ~100 s where the header says
/// 45 s is exactly the kind of drift that makes the WDT matrix in
/// `tasks/mod.rs` — which cites this constant as the reason the coach task
/// needs no watchdog — stop being evidence.
const TURN_BUDGET: Micros = Micros::from_secs(45);

/// Ceiling on the reply we will listen to. Beyond it the socket is closed and
/// what was extracted so far is used.
///
/// Not a buffer size — nothing here holds this many bytes. It is a bound on
/// TIME and on attention: a server that streams forever cannot keep the coach
/// task busy forever.
const MAX_RESPONSE_BYTES: usize = 64 * 1024;

/// The streaming read chunk, on the coach task's stack.
const CHUNK_BYTES: usize = 512;

/// The coach task's stack.
///
/// MEASURED, not derived by hand, because the hand derivation was wrong. The
/// generation scenario once died with `stack overflow in task coach` (a reboot,
/// which drops the relay mid-run). A static call-graph walk of the qemu-test
/// ELF (each function's `entry a1, N` plus its direct callees) put the
/// deepest path at 11,984 B of these 12,288: `turn_impl` was inlined into
/// `run` with ~7 KB of turn buffers as locals (the answer, the rendered
/// actions, the deferred generation, the state line, the endpoint and key
/// copies), `publish` built a 1.6 KB temporary on top of that, and
/// `generate` held the parsed `Program` by value under `parse_program`
/// (itself ~4.3 KB with `Program::new`). Add a level-1 interrupt frame and
/// FreeRTOS's own reservation and it overflowed. Over HTTPS on hardware the
/// mbedtls client handshake sits under `post`, where it would have
/// overflowed on the FIRST call.
///
/// Now every turn buffer is in [`Work`] (static), and `turn_impl`, `ask`,
/// `generate`, `fetch_program`, `parse_into`, `repair` and `install` are each
/// `#[inline(never)]` so no frame sits under one it does not need. The same
/// walk gives 5,536 B for the deepest path (`run` -> `turn_impl` -> `generate`
/// -> `parse_into` -> `parse_program`). The RUNTIME watermark
/// ([`sample_stack`]) runs ~700 B above the static figure (the task's own
/// start frame, interrupt frames, calls the walk cannot follow): at 7,552 B
/// static it measured 4,008 B free under QEMU, and on the unchanged code
/// 16 B. `test_the_coach_task_keeps_stack_headroom_on_its_deepest_path`
/// asserts 4 KB stays free on that path, the reserve for the TLS handshake
/// QEMU's plain-HTTP stub does not exercise. The big buffers stay STATIC, deliberately: 6 KB of
/// request buffer on a stack that also carries an mbedtls session is how
/// `net::session` got an intermittent overflow.
pub const STACK_BYTES: usize = 12_288;

/// Lowest priority in the system alongside the radio. It must never delay the
/// interval executor, the serial engine or the session recorder — a coach
/// sentence is a convenience and the belt is the point.
pub const PRIORITY: u8 = 3;

/// Poll interval when the mailbox is empty.
const IDLE_MS: u32 = 100;

// ---------------------------------------------------------------------------
// Configuration — NVS, and the pinning rule.
// ---------------------------------------------------------------------------

const NVS_KEY_API: &core::ffi::CStr = c"coach_key";
const NVS_KEY_URL: &core::ffi::CStr = c"coach_url";

const MAX_KEY: usize = 128;
const MAX_URL: usize = 192;

/// The ONLY host the API key is ever sent to. See the module header.
const PINNED_PREFIX: &str = "https://generativelanguage.googleapis.com/";

/// THE chat model id, defined once: `DEFAULT_URL` is built from it and
/// `GET /api/config` reports it. A macro only because `concat!` takes
/// literals.
macro_rules! chat_model_id {
    () => {
        "gemini-2.5-flash"
    };
}

/// The default endpoint, used when NVS holds no override.
///
/// It is the vendor's published `generateContent` URL for [`CHAT_MODEL`], and
/// it is a DEFAULT rather than a constant in the code path:
/// `POST /api/coach/url` overrides it, which is what lets the QEMU scenarios
/// point the device at a stub they control without a live key ever existing.
/// The Live token is minted on the SAME origin (`coach_core::token`), so this
/// stays the one configurable endpoint.
const DEFAULT_URL: &str = concat!(
    "https://generativelanguage.googleapis.com/v1beta/models/",
    chat_model_id!(),
    ":generateContent"
);

/// The chat model, as `GET /api/config` reports it (`gemini_model`).
pub const CHAT_MODEL: &str = chat_model_id!();

/// The Gemini Live model the voice client opens (`gemini_live_model`): the
/// Pi's `GEMINI_LIVE_MODEL`, in one named constant.
pub const LIVE_MODEL: &str = "gemini-3.1-flash-live-preview";

/// The Live voice (`gemini_voice`), the Pi's.
pub const LIVE_VOICE: &str = "Kore";

struct Config {
    key: FixedStr<MAX_KEY>,
    url: FixedStr<MAX_URL>,
}

static CONFIG: Mutex<Config> = Mutex::new(Config {
    key: FixedStr::new(),
    url: FixedStr::new(),
});

/// Whether the API key may be sent to `url`.
///
/// The whole exfiltration argument in one function: a configurable endpoint on
/// an unauthenticated LAN surface must not be able to collect the secret.
fn key_allowed(url: &str) -> bool {
    url.len() >= PINNED_PREFIX.len() && url.as_bytes().starts_with(PINNED_PREFIX.as_bytes())
}

/// Read the persisted configuration. Call once, from `main`, before the task.
pub fn load() {
    let mut h: sys::nvs_handle_t = 0;
    let mut cfg = lock(&CONFIG);
    cfg.url = FixedStr::from_str_truncating(DEFAULT_URL);
    if crate::net::tls::nvs_open_rw(&mut h) == sys::ESP_OK {
        let mut buf = [0u8; MAX_URL];
        if let Some(n) = crate::net::tls::nvs_read(h, NVS_KEY_URL, &mut buf) {
            if let Ok(s) = core::str::from_utf8(&buf[..n]) {
                if !s.is_empty() {
                    cfg.url = FixedStr::from_str_truncating(s);
                }
            }
        }
        let mut kbuf = [0u8; MAX_KEY];
        if let Some(n) = crate::net::tls::nvs_read(h, NVS_KEY_API, &mut kbuf) {
            if let Ok(s) = core::str::from_utf8(&kbuf[..n]) {
                cfg.key = FixedStr::from_str_truncating(s);
            }
        }
        // The buffers go out of scope here. Nothing is logged about either
        // value: not its length, not its prefix, not whether it "looks right".
        crate::net::tls::nvs_close(h);
    }
    // DELIBERATELY SAYS ONLY WHETHER, NEVER WHAT.
    logi!(
        "coach: {} key, endpoint {}",
        if cfg.key.is_empty() { "no" } else { "a" },
        if key_allowed(cfg.url.as_str()) {
            "pinned"
        } else {
            "overridden (no key will be sent)"
        }
    );
}

fn store(key: &core::ffi::CStr, value: &str) -> bool {
    let mut h: sys::nvs_handle_t = 0;
    if crate::net::tls::nvs_open_rw(&mut h) != sys::ESP_OK {
        return false;
    }
    let mut ok = crate::net::tls::nvs_write(h, key, value.as_bytes()) == sys::ESP_OK;
    if ok {
        ok = crate::net::tls::nvs_commit(h) == sys::ESP_OK;
    }
    crate::net::tls::nvs_close(h);
    ok
}

// ---------------------------------------------------------------------------
// The mailbox and the published reply. ONE job in flight, by construction.
// ---------------------------------------------------------------------------

/// Bytes of coach answer published to clients.
///
/// Shorter than the scanner's text sink (which is sized for a generated
/// program): a coaching sentence is two lines, and this is what rides in a
/// `/ws` frame every time a turn completes.
pub const REPLY_BYTES: usize = 480;

/// Bytes of rendered `actions` array.
///
/// DERIVED, and derived somewhere it can be TESTED: `coach_core::render` sizes
/// it from `scan::MAX_CALLS` x the widest entry the scanner can produce, with a
/// compile-time assertion. It was a hand-picked 384 here — smaller than a
/// single worst-case entry — and the array saturated mid-token at the DECLARED
/// maximum of four tool calls, which made `GET /api/chat` and the `/ws` coach
/// frame invalid JSON on the happy path.
const ACTIONS_BYTES: usize = coach_core::render::ACTIONS_BYTES;

/// What the coach task is asked to do. Every kind is one turn: it gets a turn
/// number, is answered on `/ws` as a `coach` frame and at `GET /api/chat`, and
/// is the ONE job in flight while it runs.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum Job {
    /// `POST /api/chat`: a conversation turn (and possibly a generation).
    Chat,
    /// `POST /api/voice/extract-intent`: recover the tool calls Gemini Live
    /// narrated instead of making.
    Extract,
    /// `POST /api/program/generate`, or `generate_workout` through
    /// `POST /api/tool`: design a workout from a description and load it.
    Generate,
}

struct Mailbox {
    /// Handed out by every enqueue, monotonic, never reused.
    next_turn: u32,
    /// Submitted and not yet picked up. `None` when idle.
    queued: Option<Job>,
    /// The job's text: the chat message, the narration, or the description.
    text: FixedStr<{ req::JOB_BYTES }>,
    /// Extract only: the `already_executed` list, rendered.
    aux: FixedStr<{ req::ALREADY_BYTES }>,
    queued_turn: u32,
    /// The STOP EPOCH the queued job was accepted in. Its tool calls are
    /// applied seconds later, and any of them that could move the belt is
    /// dropped if a Stop, reset or takeover happened in between (sweep M2).
    queued_epoch: control::StopEpoch,
    /// The turn the task is working on; 0 = none.
    in_flight: u32,
}

static MAILBOX: Mutex<Mailbox> = Mutex::new(Mailbox {
    next_turn: 1,
    queued: None,
    text: FixedStr::new(),
    aux: FixedStr::new(),
    queued_turn: 0,
    queued_epoch: control::StopEpoch::BOOT,
    in_flight: 0,
});

struct Reply {
    turn: u32,
    text: FixedStr<REPLY_BYTES>,
    /// The `actions` array body, already rendered, WITHOUT its brackets.
    actions: FixedStr<ACTIONS_BYTES>,
}

static REPLY: Mutex<Reply> = Mutex::new(Reply {
    turn: 0,
    text: FixedStr::new(),
    actions: FixedStr::new(),
});

/// Everything one turn works in. STATIC, not stack — see `STACK_BYTES`. Only
/// the coach task touches it, and it is the only task that ever will, so one
/// mutex over the set is honest rather than coarse.
///
/// THE TURN'S OWN BUFFERS LIVE HERE TOO, and that is the stack-overflow fix
/// (see `STACK_BYTES`): the answer text, the rendered actions, the deferred
/// generation, the state line and the endpoint/key copies used to be locals of
/// `turn_impl`, which is inlined into `run`, so ~7 KB of them sat underneath
/// every call the task makes.
///
/// THE BIG ONES ARE NOT HERE: they are in [`TurnMem`], on the heap for the
/// length of one job. What stays is what must outlive a job (the history
/// ring) and the small copies.
struct Work {
    history: History,
    /// This turn's copy of the configuration. Copied, not borrowed: `CONFIG`
    /// is taken by the httpd worker, and holding it across a network call
    /// would park every request on the device, Stop included.
    url: FixedStr<MAX_URL>,
    key: FixedStr<MAX_KEY>,
    send_key: bool,
    job: Option<Job>,
    job_text: FixedStr<{ req::JOB_BYTES }>,
    job_aux: FixedStr<{ req::ALREADY_BYTES }>,
    state: FixedStr<{ req::STATE_BYTES }>,
    /// A generation the chat reply asked for, DEFERRED until its loop is done
    /// with the scanner. `gen_args` is echoed in the transcript only when it
    /// came from a model reply that `validate` accepted (`gen_echo`).
    gen: bool,
    gen_echo: bool,
    gen_desc: FixedStr<{ coach_core::tool::DESC_BYTES }>,
    gen_args: FixedStr<{ coach_core::scan::ARGS_BYTES }>,
    mint_url: FixedStr<MAX_URL>,
}

/// One job's big buffers: ~12.7 KB that a `static` held for the whole boot
/// although only a running job touches them.
///
/// ON THE HEAP, FOR ONE JOB. This device has no PSRAM, and internal RAM held
/// by statics is RAM the radio and the TLS sessions do not get: with these in
/// `Work` (and the `GET /api/config` body in a static) board 1 was left 20 KB
/// after NimBLE and the controller refused to advertise
/// (`tools/check_ram_budget.py`). A job now borrows them and gives them back,
/// so an idle coach costs its stack and its history ring and nothing else.
///
/// FALLIBLE, NEVER ABORTING: an allocation that fails ends the job with a
/// sentence ([`TurnMem::try_new`] returns `None`), because an aborting
/// allocation reboots the device and a reboot drops the relay mid-run. The
/// peak is unchanged: a job holds what the static held, plus the TLS session
/// it always needed.
struct Scratch {
    scanner: ReplyScanner,
    text: FixedStr<REPLY_BYTES>,
    actions: coach_core::render::Actions,
    /// A generated program between its parse and its load (see `generate`).
    landing: Option<program_core::model::Program>,
}

/// The value a job's [`Scratch`] starts as. A `const`, so the push in
/// [`TurnMem::try_new`] copies it straight into the heap block.
const SCRATCH_INIT: Scratch = Scratch {
    scanner: ReplyScanner::new(),
    text: FixedStr::new(),
    actions: coach_core::render::Actions::new(),
    landing: None,
};

struct TurnMem {
    /// The request body. Its own block (zero-filled in place, no temporary).
    req: Vec<u8>,
    /// Exactly one [`Scratch`]. A `Vec` because `try_reserve_exact` is the
    /// fallible allocation safe Rust has.
    s: Vec<Scratch>,
}

impl TurnMem {
    /// Borrow one job's buffers, or `None` if the heap cannot spare them.
    ///
    /// NEVER INLINED: if the compiler stages `SCRATCH_INIT` on the stack
    /// before copying it, that copy sits in THIS frame, at the top of the
    /// task, and is gone before `post` and the parse go deep.
    #[inline(never)]
    fn try_new() -> Option<TurnMem> {
        let mut req = Vec::new();
        req.try_reserve_exact(req::REQ_BYTES).ok()?;
        req.resize(req::REQ_BYTES, 0);
        let mut s = Vec::new();
        s.try_reserve_exact(1).ok()?;
        s.push(SCRATCH_INIT);
        Some(TurnMem { req, s })
    }

    fn s(&mut self) -> &mut Scratch {
        &mut self.s[0]
    }
}

/// Free heap, logged when a job could not borrow its buffers.
fn free_heap() -> u32 {
    // SAFETY: an argument-free IDF accessor that returns an integer by value.
    unsafe { sys::esp_get_free_heap_size() }
}

static WORK: Mutex<Work> = Mutex::new(Work {
    history: History::new(),
    url: FixedStr::new(),
    key: FixedStr::new(),
    send_key: false,
    job: None,
    job_text: FixedStr::new(),
    job_aux: FixedStr::new(),
    state: FixedStr::new(),
    gen: false,
    gen_echo: false,
    gen_desc: FixedStr::new(),
    gen_args: FixedStr::new(),
    mint_url: FixedStr::new(),
});

/// Whether a coach job is queued or running.
fn busy() -> bool {
    let m = lock(&MAILBOX);
    m.queued.is_some() || m.in_flight != 0
}

/// Whether the coach can make a call at all: a key is stored, or the endpoint
/// is overridden (a stub, to which no key is ever sent).
fn configured() -> bool {
    let cfg = lock(&CONFIG);
    !(cfg.key.is_empty() && key_allowed(cfg.url.as_str()))
}

/// Why a job was not queued.
enum Refused {
    /// No key and the pinned endpoint: nothing could answer.
    Unconfigured,
    /// One job is already queued or running.
    Busy,
}

/// Queue one job. The ONLY way work reaches the coach task.
///
/// The stop epoch is read BEFORE `MAILBOX` is taken (no guarded-inside-MAILBOX
/// nesting); reading it a moment early is the conservative direction, since a
/// Stop in between makes the job stale.
fn enqueue(job: Job, text: &str, aux: &str) -> Result<u32, Refused> {
    if !configured() {
        return Err(Refused::Unconfigured);
    }
    let accepted = {
        let g = lock(&crate::CTX.guarded);
        control::stop_epoch(&g)
    };
    let mut m = lock(&MAILBOX);
    if m.queued.is_some() || m.in_flight != 0 {
        // ONE job in flight, by construction. Queueing would make memory a
        // function of how fast somebody types, and a queue of stale questions
        // answered minutes later is worse than a refusal.
        return Err(Refused::Busy);
    }
    let t = m.next_turn;
    m.next_turn = m.next_turn.wrapping_add(1).max(1);
    m.queued = Some(job);
    m.text = FixedStr::from_str_truncating(text);
    m.aux = FixedStr::from_str_truncating(aux);
    m.queued_turn = t;
    m.queued_epoch = accepted;
    Ok(t)
}

// ---------------------------------------------------------------------------
// The ephemeral Live token (`GET /api/config`).
// ---------------------------------------------------------------------------

/// How long after a `GET /api/config` the coach keeps ONE fresh token ready.
///
/// The voice client fetches a fresh config for every Live connection (they are
/// single-use), and the first fetch after an idle spell cannot be answered
/// with one: minting is a network call and the httpd worker waits for nothing.
/// So a fetch that finds none gets `""` plus `token_pending` and starts a
/// mint, and for this window afterwards the coach keeps one minted — which is
/// what the client's next attempt (a reconnect, a mic tap) collects. Bounded:
/// a token is good for `token::FRESH_SECS`, so this is at most a handful of
/// mints per fetch, and none at all on a device nobody is talking to.
const TOKEN_WARM: Micros = Micros::from_secs(120);

/// After a failed mint, wait this long before the next: a service that is
/// refusing must not be hammered once per idle poll.
const TOKEN_RETRY: Micros = Micros::from_secs(15);

const TOKEN_FRESH: Micros = Micros::from_secs(coach_core::token::FRESH_SECS as i64);

struct TokenSlot {
    /// The minted token, or empty. Handed out ONCE (`take_token`).
    token: FixedStr<{ coach_core::token::TOKEN_BYTES }>,
    /// When the mint STARTED: the service minted it no earlier, so freshness
    /// counted from here is conservative however slow the reply was.
    minted_at: Micros,
    /// Bumped by every key or endpoint change. A token is only ever issued
    /// under the configuration it was minted with: a change clears the slot,
    /// and a mint that was in flight across one is discarded.
    config_gen: u32,
    /// The last `GET /api/config`; `None` until the first.
    wanted_at: Option<Micros>,
    failed_at: Option<Micros>,
}

static TOKEN: Mutex<TokenSlot> = Mutex::new(TokenSlot {
    token: FixedStr::new(),
    minted_at: Micros::ZERO,
    config_gen: 0,
    wanted_at: None,
    failed_at: None,
});

/// The key or endpoint changed: drop the cached token and orphan any mint in
/// flight.
fn invalidate_token() {
    let mut t = lock(&TOKEN);
    t.token.clear();
    t.config_gen = t.config_gen.wrapping_add(1);
    t.failed_at = None;
}

/// Take the cached token if it is still fresh (handing it out at most once,
/// since a Live token is single-use to the client), and note that one is
/// wanted so the coach keeps one ready. Never blocks on the network.
fn take_token(now: Micros, out: &mut FixedStr<{ coach_core::token::TOKEN_BYTES }>) {
    out.clear();
    let mut t = lock(&TOKEN);
    if !t.token.is_empty() && now - t.minted_at < TOKEN_FRESH {
        *out = t.token;
    }
    t.token.clear();
    t.wanted_at = Some(now);
}

/// Whether the coach should mint now: one is wanted, none fresh is held, and
/// the last failure (if any) is old enough.
fn mint_due(now: Micros) -> bool {
    let t = lock(&TOKEN);
    let Some(w) = t.wanted_at else {
        return false;
    };
    if now - w > TOKEN_WARM {
        return false;
    }
    if !t.token.is_empty() && now - t.minted_at < TOKEN_FRESH {
        return false;
    }
    match t.failed_at {
        Some(f) => now - f > TOKEN_RETRY,
        None => true,
    }
}

// ---------------------------------------------------------------------------
// The task.
// ---------------------------------------------------------------------------

pub fn run(_ctx: &'static crate::context::FirmwareContext) -> ! {
    // NO `wdt::subscribe_current_task()`. See the module header: a watchdog
    // whose remedy is a reboot must not supervise a task that blocks on a
    // network call, because the reboot drops the relay mid-run.
    logi!("coach task started (not WDT-supervised — see net/coach.rs)");
    // A std `Mutex` here allocates its pthread mutex on FIRST lock, and that
    // allocation aborts (a reboot, which drops the relay) if the heap is out.
    // Take each one once now, while the heap is full, so a job that later
    // finds no memory for its buffers can still publish its sentence.
    drop(lock(&REPLY));
    drop(lock(&MAILBOX));
    drop(lock(&TOKEN));
    drop(lock(&WORK));
    drop(lock(&CONFIG));
    loop {
        crate::tasks::supervisor::stamp(crate::tasks::supervisor::Tier::Coach);
        if let Some((turn, accepted)) = take_job() {
            turn_impl(turn, accepted);
            sample_stack();
            lock(&MAILBOX).in_flight = 0;
            // Tell every `/ws` client the answer (and any belt change it
            // caused) is available. Asking is all a non-httpd task may do.
            crate::net::ws::request_push();
        } else if configured() && mint_due(crate::CTX.clock.now()) {
            mint_token();
            sample_stack();
        } else {
            crate::tasks::delay_ms(IDLE_MS);
        }
    }
}

/// Move the queued job (if any) into `WORK`. `WORK` is taken outside
/// `MAILBOX`, never the reverse; the httpd worker takes only `MAILBOX`.
#[inline(never)]
fn take_job() -> Option<(u32, control::StopEpoch)> {
    let mut w = lock(&WORK);
    let mut m = lock(&MAILBOX);
    let job = m.queued.take()?;
    m.in_flight = m.queued_turn;
    w.job = Some(job);
    w.job_text = m.text;
    w.job_aux = m.aux;
    Some((m.queued_turn, m.queued_epoch))
}

/// Smallest free stack ever seen on this task, in bytes; `u32::MAX` before
/// the first sample. Only the coach task writes it.
static STACK_LOW: core::sync::atomic::AtomicU32 = core::sync::atomic::AtomicU32::new(u32::MAX);

/// Replace the `STACK_BYTES` arithmetic with a measurement, taken after each
/// job has unwound (the watermark is the deepest point ever reached, so the
/// sample can be taken late). LOGS ONLY ON A NEW MINIMUM: the watermark only
/// falls, so the lines this can ever emit are bounded by the distinct minima.
/// `test_coach.py` asserts the floor from this line. Same pattern, and the
/// same plain load/compare/store, as `ble::ftms::sample_host_stack`.
#[inline(never)]
fn sample_stack() {
    use core::sync::atomic::Ordering;
    // SAFETY: `uxTaskGetStackHighWaterMark(NULL)` reads the calling task's own
    // TCB and returns a byte count. No pointer is dereferenced by us and
    // nothing is retained.
    let free = unsafe { sys::uxTaskGetStackHighWaterMark(core::ptr::null_mut()) } as u32;
    if free < STACK_LOW.load(Ordering::Relaxed) {
        STACK_LOW.store(free, Ordering::Relaxed);
        logi!("coach: task stack low-water {} bytes free of {}", free, STACK_BYTES);
    }
}

/// Copy the configuration into `w` for one round trip. Returns false when the
/// pinned endpoint has no key to send — nothing could answer.
fn load_turn_config(w: &mut Work) {
    let cfg = lock(&CONFIG);
    w.url = cfg.url;
    w.send_key = key_allowed(cfg.url.as_str()) && !cfg.key.is_empty();
    if w.send_key {
        w.key = cfg.key;
    } else {
        w.key.clear();
    }
}

/// One complete job: ask, validate, apply, publish.
///
/// `accepted` is the stop epoch the job was queued in; every action is
/// checked against it as it is applied (see [`apply`]). NEVER INLINED, and
/// it keeps no buffer of its own: everything it builds lives in [`Work`] or
/// in the job's [`TurnMem`], which it borrows here and frees on return.
#[inline(never)]
fn turn_impl(turn: u32, accepted: control::StopEpoch) {
    let started = crate::CTX.clock.now();
    let mut guard = lock(&WORK);
    let w = &mut *guard;
    load_turn_config(w);
    if !w.send_key && key_allowed(w.url.as_str()) {
        publish(turn, "The coach is not set up on this machine yet.", "");
        return;
    }
    let Some(mut m) = TurnMem::try_new() else {
        logw!("coach: turn {} has no memory for its buffers (heap free {})", turn, free_heap());
        publish(turn, "The coach is short of memory just now. Try again in a moment.", "");
        return;
    };
    w.gen = false;
    let job = w.job.take().unwrap_or(Job::Chat);

    if job == Job::Generate {
        // A description straight from a client, not from a model reply: its
        // `args` are not echoed, because nothing vouches for their shape.
        w.gen = true;
        w.gen_echo = false;
        w.gen_desc.clear();
        for b in w.job_text.as_bytes().iter().take(coach_core::tool::DESC_BYTES) {
            w.gen_desc.push_byte(coach_core::tool::sanitise(*b));
        }
    } else if !ask(w, &mut m, job, turn, accepted, started) {
        return;
    }

    // The generation is a SECOND call, made once the reply's own loop is done
    // with the scanner, which it reuses.
    if w.gen {
        let outcome = generate(w, &mut m, started);
        let args = if w.gen_echo { Some(&w.gen_args) } else { None };
        // `Some(&args)` only when this call reached `validate` from a model
        // reply and was ACCEPTED, and `validate` refuses anything that is not
        // `is_intact()`, so the object is balanced by the same predicate
        // `push_call` uses.
        m.s().actions.push("generate_workout", args, outcome);
    }

    // COMMITTED ONLY NOW, and only for a conversation. Nothing was written to
    // the ring while the turn could still fail — see `coach_core::hist` for
    // why a ring cannot be rolled back.
    if job == Job::Chat {
        let msg = truncated(w.job_text.as_str(), req::MSG_BYTES);
        w.history.push(Role::User, msg);
        let text = &m.s().text;
        if !text.is_empty() {
            w.history.push(Role::Model, text.as_str());
        }
    }
    let s = m.s();
    publish(turn, s.text.as_str(), s.actions.as_str());
}

/// The model round trip of a Chat or Extract job: build, post, read, apply.
/// Returns false when it has already published a failure.
///
/// A FRAME OF ITS OWN (see `STACK_BYTES`): the request builders and the
/// state line inline into whoever calls them, and in `turn_impl` they sat
/// under the generation's parse as well.
#[inline(never)]
fn ask(
    w: &mut Work,
    m: &mut TurnMem,
    job: Job,
    turn: u32,
    accepted: control::StopEpoch,
    started: Micros,
) -> bool {
    let built = if job == Job::Chat {
        render_state_line(&mut w.state);
        let msg = truncated(w.job_text.as_str(), req::MSG_BYTES);
        req::build_chat(&mut m.req[..], &w.history, w.state.as_str(), msg)
    } else {
        req::build_extract(&mut m.req[..], w.job_text.as_str(), w.job_aux.as_str())
    };
    let Some(n) = built else {
        // Cannot happen without a cap changing (the worst case is a
        // compile-time assertion), and is still handled: a truncated body
        // would cost a round trip to be told it was invalid.
        publish(turn, "I could not put that message together.", "");
        return false;
    };
    let s = &mut m.s[0];
    s.scanner.reset();
    let key = if w.send_key { Some(&w.key) } else { None };
    let outcome = post(w.url.as_str(), key, &m.req[..n], &mut s.scanner, started);
    match outcome {
        Err(e) => {
            // NAMES THE FAILURE, NOT THE ENDPOINT AND NEVER THE KEY.
            logw!("coach: turn {} failed (err {})", turn, e);
            publish(turn, "I could not reach the coach just now.", "");
            return false;
        }
        Ok(status) if !(200..300).contains(&status) => {
            logw!("coach: turn {} answered {}", turn, status);
            publish(turn, "The coach service turned that request down.", "");
            return false;
        }
        Ok(_) => {}
    }
    if s.scanner.malformed && s.scanner.text.is_empty() && s.scanner.n_calls == 0 {
        publish(turn, "The coach sent something I could not read.", "");
        return false;
    }
    if job == Job::Chat {
        for b in s.scanner.text.as_bytes().iter().take(REPLY_BYTES) {
            s.text.push_byte(*b);
        }
    }
    // An extraction's prose is the model talking to itself about a
    // narration; only its calls mean anything, so its text is dropped.
    apply_calls(w, s, accepted, job == Job::Extract);
    true
}

/// `s` cut to at most `n` bytes on a character boundary.
fn truncated(s: &str, n: usize) -> &str {
    if s.len() <= n {
        return s;
    }
    let mut end = n;
    while end > 0 && !s.is_char_boundary(end) {
        end -= 1;
    }
    &s[..end]
}

/// Validate and apply the reply's tool calls, in the order the model emitted
/// them. A `generate_workout` is DEFERRED into `w.gen`.
///
/// `exclude_done`: an extraction's `already_executed` list (in `w.job_aux`)
/// is ENFORCED here, not left to the prompt — a model that ignored the
/// sentence and returned the `skip_interval` Live already made would skip a
/// second interval.
#[inline(never)]
fn apply_calls(w: &mut Work, s: &mut Scratch, accepted: control::StopEpoch, exclude_done: bool) {
    for i in 0..s.scanner.n_calls {
        let call = &s.scanner.calls[i];
        let mut result: FixedStr<{ coach_core::render::RESULT_BYTES }> = FixedStr::new();
        if exclude_done && req::is_listed(w.job_aux.as_str(), call.name.as_str()) {
            s.actions
                .push_call(call, "already done by the voice assistant, so not repeated");
            continue;
        }
        match validate(call) {
            Ok(action) => {
                // THE SAME CLAMPED VALUE IS DESCRIBED AND APPLIED. One
                // rendering, so what the user is told and what the belt was
                // asked for cannot diverge — WHICH REQUIRES EVERY ACTION TO
                // HAVE A FAILURE BRANCH. `describe` runs first and `apply`
                // overrides it only on failure, so an action that cannot
                // report failure reports success unconditionally. That is
                // exactly what `stop_treadmill` did: it said "treadmill
                // stopped" for a manually commanded belt it never touched.
                describe(&action, &mut result);
                if let Action::GenerateWorkout(d) = action {
                    // Its entry is pushed with its OUTCOME, after the loop.
                    w.gen = true;
                    w.gen_echo = true;
                    w.gen_desc = d;
                    w.gen_args = call.args;
                    continue;
                }
                // A DEFERRED COMMAND MAY HAVE GONE STALE: `apply` checks
                // `accepted` against the device's stop epoch.
                if let Some(why) = apply(&action, accepted) {
                    result = FixedStr::from_str_truncating(why);
                }
            }
            Err(r) => result = FixedStr::from_str_truncating(r.message()),
        }
        // `push_call` — not `push` — because the decision about whether the
        // argument object may be echoed verbatim is `ToolCall::is_intact()`,
        // and it belongs next to the flags that set it rather than at each
        // call site.
        s.actions.push_call(call, result.as_str());
    }
    if s.scanner.too_many_calls {
        s.actions.push(
            "ignored",
            None,
            "the coach asked for more changes than one turn may make",
        );
    }
}

/// Apply one already-clamped action. Returns an override message when the
/// device refused it.
///
/// EVERY BRANCH GOES THROUGH THE EXISTING PATH. `control::command` is the one
/// path to the belt and `ProgramState` is the one interval executor; the coach
/// is just another owner. There is no code here that decides whether a motion
/// is safe.
///
/// STALENESS (sweep M2). `accepted` is the stop epoch the message was queued
/// in. Motion is refused, under the same guarded hold that would command it,
/// if a Stop, reset or console takeover has happened since; Start/Resume arm
/// the entry fence so the check sits inside their own transaction. Skip relies
/// on the caller's precheck plus the executor's own rule that an ordinary
/// command never mints a lease (`control::hold_lease`), and on a Stop having
/// ended the program.
///
/// CALLED FROM TWO PLACES: the coach task (a model reply's calls, fenced on
/// the epoch the job was queued in) and `POST /api/tool` on the httpd worker
/// (fenced on the epoch read as the request arrived). Neither holds a lock
/// when it calls this; this takes `program` then `guarded`, never the reverse.
///
/// NEVER INLINED, so its lock guards and plans are never reserved underneath
/// the deepest call the coach task makes (see `STACK_BYTES`).
#[inline(never)]
fn apply(action: &Action, accepted: control::StopEpoch) -> Option<&'static str> {
    // The precheck every action gets. Motion repeats it atomically with the
    // command below; for Skip it is the whole check.
    if let Some(why) = stale_now(action, accepted) {
        return Some(why);
    }
    let now = crate::CTX.clock.now();
    match action {
        // Through the app's motion router, fenced on the turn's epoch: the
        // staleness check and the command share one guarded hold there.
        Action::SetSpeed(s) => motion_outcome(route_motion(
            MotionOrigin::Coach,
            Some(*s),
            None,
            Some(accepted),
        )),
        Action::SetIncline(i) => motion_outcome(route_motion(
            MotionOrigin::Coach,
            None,
            Some(*i),
            Some(accepted),
        )),
        Action::StartWorkout => {
            if !control::may_start_program() {
                return Some(control::PROXY_ONLY_REASON);
            }
            let mut p = lock(&crate::CTX.program);
            if p.program().is_none() {
                return Some("there is no workout loaded to start");
            }
            if let Some(why) = arm_entry_fence(action, accepted) {
                return Some(why);
            }
            let started = start_transaction(&mut p, now, 0, 0, LeaseKind::NoDeadline);
            match (started, disarm_entry_fence()) {
                (Ok(()), _) => None,
                (Err(_), Some(why)) => Some(why),
                (Err(_), None) => Some("the treadmill refused to start the workout"),
            }
        }
        Action::StopTreadmill => {
            // THROUGH THE SAME STOP THE HTTP ENDPOINT USES, and the answer
            // comes from what HAPPENED rather than from what was asked for.
            //
            // This was the one action with no failure branch, which — given
            // that `describe()` runs before `apply()` and only a failure
            // overrides it — meant the transcript said "treadmill stopped"
            // unconditionally. It said that for a belt commanded manually,
            // which `ProgramState::stop()` alone never touched: with no
            // program running its plan is EMPTY, and an empty plan releases
            // the executor's lease and nothing else. The user asked the coach
            // to stop the treadmill and was told it had stopped while it ran.
            let mut p = lock(&crate::CTX.program);
            let plan = p.stop();
            if drive_stop(plan) {
                None
            } else {
                Some("I could not stop the belt — use the stop button")
            }
        }
        Action::PauseProgram => {
            let mut p = lock(&crate::CTX.program);
            if !p.running() || p.paused() {
                return Some("no workout is running");
            }
            match pause_transaction(&mut p, now) {
                Ok(PauseOutcome::Paused) => None,
                Ok(PauseOutcome::NotRunning) => Some("no workout is running"),
                Err(_) => Some("the treadmill refused to pause the workout"),
            }
        }
        Action::ResumeProgram => {
            let mut p = lock(&crate::CTX.program);
            if !p.running() || !p.paused() {
                return Some("no workout is paused");
            }
            if let Some(why) = arm_entry_fence(action, accepted) {
                return Some(why);
            }
            let resumed = resume_transaction(&mut p, now, LeaseKind::NoDeadline);
            match (resumed, disarm_entry_fence()) {
                (Ok(()), _) => None,
                (Err(_), Some(why)) => Some(why),
                (Err(_), None) => Some("the treadmill refused to resume the workout"),
            }
        }
        Action::SkipInterval => {
            let mut p = lock(&crate::CTX.program);
            // REPEATED UNDER THE PROGRAM LOCK (program then guarded): a Stop
            // and a fresh Start between the precheck and here would otherwise
            // let this Skip advance a workout it was never about.
            if let Some(why) = stale_now(action, accepted) {
                return Some(why);
            }
            if !p.running() {
                return Some("no workout is running");
            }
            let plan = p.skip(now);
            let ended = !p.running();
            let _ = drive(plan, ended);
            None
        }
        Action::ExtendInterval(s) => {
            let mut p = lock(&crate::CTX.program);
            if p.extend_current(*s as i64) {
                None
            } else {
                Some("no workout is running")
            }
        }
        // THE RECORDS TIER'S OWN LOAD (`POST /api/workouts/{id}/load`'s
        // path), then — only when asked, and only through the Start branch
        // above with its own fence — a start.
        Action::LoadWorkout { id, start } => {
            if !crate::net::records::load_saved_workout(id.as_str()) {
                return Some("I could not find a saved workout by that name or id");
            }
            if *start {
                apply(&Action::StartWorkout, accepted)
            } else {
                None
            }
        }
        // Handled by the caller: it is a second model call, not a local effect.
        Action::GenerateWorkout(_) => None,
    }
}

/// What the transcript says about a routed motion.
fn motion_outcome(r: Result<(), MotionReject>) -> Option<&'static str> {
    match r {
        Ok(()) => None,
        Err(MotionReject::Stale) => Some(coach_core::stale::STALE_REASON),
        Err(MotionReject::Control(control::Reject::NotOwner)) => {
            Some("a workout is running, so I left the belt alone")
        }
        Err(MotionReject::Control(control::Reject::ProxyOnly)) => Some(control::PROXY_ONLY_REASON),
        Err(MotionReject::ConsoleHasBelt) => {
            Some("the console has the belt; resume the workout to take it back")
        }
        Err(MotionReject::Control(_)) => Some("the treadmill refused that change"),
    }
}

/// The stale refusal for `action`, decided under the safety lock.
///
/// `None` while a relay fault is latched: the controller refuses every motion
/// and entry then, and a latched fault can re-log its record every sample
/// (moving the epoch), so its own answer is the truthful one to report.
///
/// Due safety deadlines are advanced first (`control::stop_epoch_after_due`),
/// with the clock read INSIDE the hold, so an emergency the command itself
/// would have fired lands before the comparison rather than after it.
fn stale_under_lock(
    g: &mut crate::context::Guarded,
    action: &Action,
    accepted: control::StopEpoch,
) -> Option<&'static str> {
    let now = crate::CTX.clock.now();
    let epoch = control::stop_epoch_after_due(g, now);
    if g.controller.fault_latched() {
        return None;
    }
    coach_core::stale::refuse_if_stale(action, &accepted, &epoch)
}

/// The precheck at the top of `apply`. For motion it is repeated atomically
/// with the command; for the rest it is the whole check.
fn stale_now(action: &Action, accepted: control::StopEpoch) -> Option<&'static str> {
    if !coach_core::stale::needs_fresh_epoch(action) {
        return None;
    }
    let mut g = lock(&crate::CTX.guarded);
    stale_under_lock(&mut g, action, accepted)
}

/// Check, then arm the entry fence for a deferred Start/Resume. Called with
/// the PROGRAM lock held, which the caller keeps until [`disarm_entry_fence`]:
/// that is what makes the fence this transaction's alone.
fn arm_entry_fence(action: &Action, accepted: control::StopEpoch) -> Option<&'static str> {
    let mut g = lock(&crate::CTX.guarded);
    if let Some(why) = stale_under_lock(&mut g, action, accepted) {
        return Some(why);
    }
    control::fence_program_entry(&mut g, accepted);
    None
}

/// Disarm the fence (a refusal before entry leaves it armed) and say whether
/// the transaction failed BECAUSE the fence found the turn stale. Asking the
/// fence rather than re-comparing epochs matters: a refused entry's own
/// rollback records an emergency and moves the epoch.
fn disarm_entry_fence() -> Option<&'static str> {
    let mut g = lock(&crate::CTX.guarded);
    if control::clear_program_entry_fence(&mut g) {
        Some(coach_core::stale::STALE_REASON)
    } else {
        None
    }
}

/// The generation call, and the one place a coach-built workout becomes real.
///
/// It lands through `program_core::json::parse_program` and `ProgramState::load`
/// — the SAME two calls `POST /api/program/load` makes, with the same clamps
/// (`Interval::new`) and the same history write (`records::record_loaded`).
/// Loaded, NOT started: the Pi's `generate_workout` does not start either, and
/// a belt that starts because a sentence was ambiguous is not a thing this
/// device will do.
///
/// THE STACK SHAPE IS DELIBERATE (see `STACK_BYTES`). `parse_program` and the
/// `Program::new` under it are ~4.3 KB of frames on their own (measured), and
/// a `Program` held BY VALUE here — the parse result, its salvage re-parse,
/// the moved binding, the copy into `load` — made this frame 4 KB on top of
/// them. So nothing here holds a `Program`: [`parse_into`] writes it straight
/// into the job's `landing`, and [`install`] moves it into the engine from a frame
/// that is not underneath the parse.
#[inline(never)]
fn generate(w: &mut Work, m: &mut TurnMem, started: Micros) -> &'static str {
    if let Some(why) = fetch_program(w, m, started) {
        return why;
    }
    let s = m.s();

    // Truncation repair — `program_engine.generate_program`'s brace salvage.
    // Tried ONLY after the honest parse has failed, so a well-formed reply is
    // never "repaired".
    s.landing = None;
    if !parse_into(s.scanner.text.as_bytes(), &mut s.landing) && repair(&mut s.scanner.text) {
        parse_into(s.scanner.text.as_bytes(), &mut s.landing);
    }
    let Some(program) = s.landing.as_ref() else {
        return "the coach did not send a workout I could use";
    };

    // History write BEFORE the program lock, exactly as `net::program` does it,
    // so a 4 KB sector erase never sits inside the section the interval
    // executor contends for.
    let history_id = crate::net::records::record_loaded(program, w.gen_desc.as_str());
    install(&mut s.landing, history_id.as_ref());
    "workout ready — say start when you are"
}

/// The salvage, in a frame of its own: it rebuilds the text through a
/// full-size `FixedStr` copy (~2 KB), which must be gone before the parse.
#[inline(never)]
fn repair(text: &mut FixedStr<{ coach_core::scan::TEXT_BYTES }>) -> bool {
    salvage::repair_program(text)
}

/// The generation round trip, in a frame of its own so the request builder
/// is not underneath the parse. `Some(reason)` on failure.
#[inline(never)]
fn fetch_program(w: &mut Work, m: &mut TurnMem, started: Micros) -> Option<&'static str> {
    let Some(n) = req::build_program(&mut m.req[..], w.gen_desc.as_str()) else {
        return Some("I could not put that workout request together");
    };
    let s = &mut m.s[0];
    s.scanner.reset();
    let key = if w.send_key { Some(&w.key) } else { None };
    match post(w.url.as_str(), key, &m.req[..n], &mut s.scanner, started) {
        Err(_) => Some("I could not reach the coach to build that workout"),
        Ok(s) if !(200..300).contains(&s) => {
            Some("the coach service turned the workout request down")
        }
        Ok(_) => None,
    }
}

/// `parse_program` into `slot`, so the caller's frame holds no `Program`.
#[inline(never)]
fn parse_into(text: &[u8], slot: &mut Option<program_core::model::Program>) -> bool {
    match program_core::json::parse_program(text) {
        Ok(p) => {
            *slot = Some(p);
            true
        }
        Err(_) => false,
    }
}

/// Move the landed program into the engine, as `POST /api/program/load` does.
#[inline(never)]
fn install(
    slot: &mut Option<program_core::model::Program>,
    history_id: Option<&FixedStr<{ program_core::record::MAX_ID }>>,
) {
    let Some(program) = slot.take() else {
        return;
    };
    let mut p = lock(&crate::CTX.program);
    // Loading over a RUNNING program stops it first, belt and all — the same
    // rule `POST /api/program/load` follows, and for the same reason: a moving
    // belt under a program that no longer exists is not a state this device
    // will hold. DRIVEN UNDER THE PROGRAM LOCK, before the load, as
    // `records::install` does (`drive`'s own contract): driven after the lock
    // was dropped, a Start landing in between could be zeroed and released by
    // the OLD program's stop plan while the new one reported itself running.
    let stop = p.stop();
    if !stop.is_empty() {
        let _ = drive(stop, true);
    }
    match history_id {
        Some(id) => crate::net::session::set_current(id),
        None => crate::net::session::set_current(&safety_core::FixedStr::new()),
    }
    p.load(program);
}

/// The device-state sentence handed to the model (`coach_core::state`). NO
/// WALL-CLOCK TIME: this device has no RTC and no SNTP, so the only times it
/// can honestly offer are the ones the session counted.
///
/// Three locks, taken one after another and NEVER nested (`guarded`, then the
/// heart-rate state, then `program`), so this adds no lock-order pair.
fn render_state_line(out: &mut FixedStr<{ req::STATE_BYTES }>) {
    use coach_core::state::{Program as P, Running, Snapshot};
    let (speed, incline) = {
        let g = lock(&crate::CTX.guarded);
        (
            g.controller.speed_tenths().get(),
            g.controller.incline_half_percent().get(),
        )
    };
    let reading = crate::hr::with(|s| s.reading);
    let heart_rate = if reading.is_displayable() {
        Some(reading.bpm)
    } else {
        None
    };
    let p = lock(&crate::CTX.program);
    let program = match p.program() {
        Some(prog) if p.running() => {
            let cur = p.current_interval();
            let iv = prog.intervals().get(cur);
            P::Running(Running {
                paused: p.paused(),
                interval: cur,
                intervals: prog.len(),
                interval_name: iv.map(|i| i.name.as_str()).unwrap_or(""),
                interval_remaining_s: iv.map(|i| i64::from(i.duration_s())).unwrap_or(0)
                    - p.interval_elapsed(),
                elapsed_s: p.total_elapsed(),
                remaining_s: p.total_duration() - p.total_elapsed(),
            })
        }
        Some(_) => P::Loaded,
        None => P::None,
    };
    coach_core::state::render(
        &Snapshot {
            speed_tenths: speed,
            incline_half: incline,
            heart_rate,
            program,
        },
        out,
    );
}

/// Publish a finished turn.
///
/// IN PLACE, with no temporary: `r.actions = FixedStr::from_str_truncating(..)`
/// built a ~1.6 KB `FixedStr` on this frame and moved it, which made `publish`
/// a 3.3 KB frame on top of `run`'s — the deepest path the task had, measured.
fn publish(turn: u32, text: &str, actions: &str) {
    let mut r = lock(&REPLY);
    r.turn = turn;
    r.text.clear();
    // THE SAME FILTER `coach_core::render` APPLIES TO A NAME AND A RESULT. It
    // was three hand-written copies of this loop with the tool NAME left out
    // entirely; one shared function cannot have that divergence.
    for b in text.as_bytes() {
        r.text.push_byte(coach_core::tool::sanitise(*b));
    }
    r.actions.clear();
    r.actions.push_str(actions);
}

// ---------------------------------------------------------------------------
// The token mint.
// ---------------------------------------------------------------------------

/// A response sink that keeps the first bytes of a small reply. The token
/// response is a few hundred bytes; anything past the buffer is dropped and
/// `parse_token` then refuses the truncated object.
struct Capture<'a> {
    buf: &'a mut [u8],
    len: usize,
}

impl Sink for Capture<'_> {
    fn take(&mut self, chunk: &[u8]) {
        let room = self.buf.len() - self.len;
        let n = chunk.len().min(room);
        self.buf[self.len..self.len + n].copy_from_slice(&chunk[..n]);
        self.len += n;
    }
    fn done(&mut self) {}
}

/// Bytes of a mint response we keep. Well over a real one.
const MINT_CAPTURE_BYTES: usize = 1024;

/// Back the mint off — but only under the configuration it started with: a
/// key or endpoint change since (`invalidate_token`) cleared the backoff for
/// the new one, and a stale failure must not reinstate it.
fn mint_failed(gen: u32, started: Micros) {
    let mut t = lock(&TOKEN);
    if t.config_gen == gen {
        t.failed_at = Some(started);
    }
}

/// Mint one ephemeral Live token and cache it. On the coach task, never on
/// httpd. THE TOKEN IS NEVER LOGGED, and neither is the key: the lines below
/// say whether, never what.
#[inline(never)]
fn mint_token() {
    let started = crate::CTX.clock.now();
    // Read BEFORE the configuration is copied, so a change racing this mint
    // can only orphan it, never be missed.
    let gen = lock(&TOKEN).config_gen;
    let mut guard = lock(&WORK);
    let w = &mut *guard;
    load_turn_config(w);
    if !coach_core::token::endpoint_for(w.url.as_str(), &mut w.mint_url) {
        mint_failed(gen, started);
        return;
    }
    // The key goes only where `key_allowed` says, exactly as for a turn: the
    // DERIVED mint URL of the pinned chat URL is the pinned host.
    let send_key = key_allowed(w.mint_url.as_str()) && !w.key.is_empty();
    if !send_key && key_allowed(w.mint_url.as_str()) {
        return;
    }
    let key = if send_key { Some(&w.key) } else { None };
    // The capture borrows its 1 KB for this mint only, like a turn's buffers
    // (see `TurnMem`). No memory: the mint fails and is retried after
    // `TOKEN_RETRY`, exactly as an unreachable service is.
    let mut buf = Vec::new();
    if buf.try_reserve_exact(MINT_CAPTURE_BYTES).is_err() {
        mint_failed(gen, started);
        logw!("coach: live token mint has no memory (heap free {})", free_heap());
        return;
    }
    buf.resize(MINT_CAPTURE_BYTES, 0);
    let mut cap = Capture {
        buf: &mut buf[..],
        len: 0,
    };
    let outcome = post(
        w.mint_url.as_str(),
        key,
        coach_core::token::TOKEN_REQUEST.as_bytes(),
        &mut cap,
        started,
    );
    let got = cap.len;
    let now = crate::CTX.clock.now();
    let mut minted: FixedStr<{ coach_core::token::TOKEN_BYTES }> = FixedStr::new();
    let ok = matches!(outcome, Ok(s) if (200..300).contains(&s))
        && coach_core::token::parse_token(&buf[..got], &mut minted);
    let mut t = lock(&TOKEN);
    if t.config_gen != gen {
        // The key or endpoint changed while this was in flight: whatever it
        // brought back belongs to the old configuration.
        return;
    }
    if ok {
        t.token = minted;
        t.minted_at = started;
        t.failed_at = None;
        drop(t);
        logi!("coach: live token ready");
    } else {
        t.failed_at = Some(now);
        drop(t);
        match outcome {
            Err(e) => logw!("coach: live token mint failed (err {})", e),
            Ok(s) => logw!("coach: live token mint answered {}", s),
        }
    }
}

// ---------------------------------------------------------------------------
// The HTTP client. The ONLY FFI in this file.
// ---------------------------------------------------------------------------

/// Where a streamed response goes: the reply scanner for a model call, a small
/// capture buffer for a token mint. Both are bounded by their own caps.
trait Sink {
    fn take(&mut self, chunk: &[u8]);
    fn done(&mut self);
}

impl Sink for ReplyScanner {
    fn take(&mut self, chunk: &[u8]) {
        self.push_all(chunk);
    }
    fn done(&mut self) {
        self.finish_stream();
    }
}

/// POST `body`, stream the response through `sink`, return the status code.
///
/// Streaming rather than `esp_http_client_perform`: `perform` hands the whole
/// body to a callback (or buffers it), and the whole body is a remote server's
/// choice of size. `open`/`write`/`fetch_headers`/`read` lets the reply pass
/// through one [`CHUNK_BYTES`] buffer that is reused, so resident memory is a
/// constant.
fn post(
    url: &str,
    key: Option<&FixedStr<MAX_KEY>>,
    body: &[u8],
    sink: &mut dyn Sink,
    started: Micros,
) -> Result<i32, i32> {
    // Both must be NUL-terminated for the C API, and both are bounded.
    let mut url_c = [0u8; MAX_URL + 1];
    if url.len() >= url_c.len() {
        return Err(sys::ESP_ERR_INVALID_SIZE);
    }
    url_c[..url.len()].copy_from_slice(url.as_bytes());
    let mut key_c = [0u8; MAX_KEY + 1];
    if let Some(k) = key {
        if k.len() >= key_c.len() {
            return Err(sys::ESP_ERR_INVALID_SIZE);
        }
        key_c[..k.len()].copy_from_slice(k.as_bytes());
    }

    let mut cfg: sys::esp_http_client_config_t = zeroed();
    cfg.url = url_c.as_ptr() as *const core::ffi::c_char;
    cfg.method = sys::esp_http_client_method_t_HTTP_METHOD_POST;
    cfg.timeout_ms = HTTP_TIMEOUT_MS;
    cfg.buffer_size = CHUNK_BYTES as i32;
    cfg.buffer_size_tx = 1024;
    // A redirect must NOT be followed: the key is scoped to the pinned host by
    // `key_allowed`, and a 302 is the pinned host asking us to send it
    // somewhere else. Refuse and report the status.
    cfg.disable_auto_redirect = true;
    // The CA bundle. See the module header for the measured flash cost.
    cfg.crt_bundle_attach = Some(sys::esp_crt_bundle_attach);

    // SAFETY: `cfg` is a live borrow for the call; IDF copies the strings it
    // keeps out of it (esp_http_client_init duplicates url/host/path), and
    // `url_c` outlives the call regardless. A null return is the only failure
    // signal the C API offers.
    let client = unsafe { sys::esp_http_client_init(&cfg) };
    if client.is_null() {
        return Err(sys::ESP_FAIL);
    }
    let rc = post_inner(client, key.map(|_| &key_c), body, sink, started);
    // SAFETY: `client` is the live handle from `init`, used for the last time
    // here. `cleanup` closes the connection and frees IDF's own state.
    unsafe {
        sys::esp_http_client_cleanup(client);
    }
    rc
}

/// The body of [`post`], split out so `cleanup` runs on every exit path.
fn post_inner(
    client: sys::esp_http_client_handle_t,
    key_c: Option<&[u8; MAX_KEY + 1]>,
    body: &[u8],
    sink: &mut dyn Sink,
    started: Micros,
) -> Result<i32, i32> {
    // SAFETY: `client` is live; both arguments are NUL-terminated byte strings
    // that outlive the call, and IDF copies what it retains.
    let mut rc = unsafe {
        sys::esp_http_client_set_header(
            client,
            c"Content-Type".as_ptr(),
            c"application/json".as_ptr(),
        )
    };
    // CHECKED BEFORE THE NEXT CALL, not after both. Assigning over `rc` and
    // testing once means a failed Content-Type is ERASED by a successful
    // auth header — the request would then go out as the wrong media type and
    // come back 400, with nothing on the device naming the cause.
    if rc != sys::ESP_OK {
        return Err(rc);
    }
    if let Some(k) = key_c {
        // THE KEY GOES IN A HEADER, NEVER IN THE URL. See the module header.
        // SAFETY: as above — live handle, NUL-terminated buffer that outlives
        // the call.
        rc = unsafe {
            sys::esp_http_client_set_header(
                client,
                c"x-goog-api-key".as_ptr(),
                k.as_ptr() as *const core::ffi::c_char,
            )
        };
        if rc != sys::ESP_OK {
            return Err(rc);
        }
    }

    // THE WHOLE-TURN CEILING, BEFORE EVERY BLOCKING STEP. `open` is DNS + TCP
    // + the TLS handshake and is bounded only by `timeout_ms`; so are the
    // write loop and `fetch_headers`; and `generate` makes a second full set
    // of them with the ORIGINAL `started`. Checking only the read loop
    // described a 45 s turn and permitted about twice that.
    if over_budget(started) {
        return Err(sys::ESP_ERR_TIMEOUT);
    }
    // SAFETY: `client` is live; the length is the body we are about to write.
    let rc = unsafe { sys::esp_http_client_open(client, body.len() as i32) };
    if rc != sys::ESP_OK {
        return Err(rc);
    }

    let mut sent = 0usize;
    while sent < body.len() {
        if over_budget(started) {
            return Err(sys::ESP_ERR_TIMEOUT);
        }
        // SAFETY: `client` is live and open; the pointer/length name a
        // sub-slice of `body`, which outlives the call and is only read.
        let n = unsafe {
            sys::esp_http_client_write(
                client,
                body.as_ptr().add(sent) as *const core::ffi::c_char,
                (body.len() - sent) as core::ffi::c_int,
            )
        };
        if n <= 0 {
            return Err(sys::ESP_FAIL);
        }
        sent += n as usize;
    }

    if over_budget(started) {
        return Err(sys::ESP_ERR_TIMEOUT);
    }
    // SAFETY: `client` is live and the request has been written.
    let content = unsafe { sys::esp_http_client_fetch_headers(client) };
    if content < 0 {
        return Err(sys::ESP_FAIL);
    }
    // SAFETY: reads an integer out of the live client.
    let status = unsafe { sys::esp_http_client_get_status_code(client) };

    let mut chunk = [0u8; CHUNK_BYTES];
    let mut total = 0usize;
    loop {
        if over_budget(started) {
            // The whole-turn ceiling. Whatever arrived is what we have; the
            // socket is closed by `cleanup`.
            break;
        }
        // SAFETY: `client` is live; `chunk` is a live exclusive borrow and IDF
        // writes at most the length passed.
        let n = unsafe {
            sys::esp_http_client_read(
                client,
                chunk.as_mut_ptr() as *mut core::ffi::c_char,
                CHUNK_BYTES as i32,
            )
        };
        if n <= 0 {
            break;
        }
        sink.take(&chunk[..n as usize]);
        total += n as usize;
        if total >= MAX_RESPONSE_BYTES {
            break;
        }
    }
    sink.done();
    Ok(status)
}

/// Whether the turn that began at `started` has used its whole budget.
///
/// ONE predicate, so every step of every round trip in a turn is bounded by
/// the same number the module header quotes.
fn over_budget(started: Micros) -> bool {
    crate::CTX.clock.now() - started > TURN_BUDGET
}

fn zeroed<T>() -> T {
    // SAFETY: `esp_http_client_config_t` is a bindgen POD of integers,
    // pointers and function pointers; all-zero is a valid initial value and is
    // the C API's own convention for "default". Every field the client needs is
    // set explicitly by the caller.
    unsafe { core::mem::zeroed() }
}

// ---------------------------------------------------------------------------
// Endpoints. Every handler is THIN: the counting rule in
// check_unsafe_budget.py attributes the whole body of an `unsafe extern "C"`
// fn to the unsafe budget, so each one reads the raw field a callback must and
// delegates to safe code.
// ---------------------------------------------------------------------------

/// Largest `POST /api/chat` body. The message itself is capped at
/// `req::MSG_BYTES`; the rest is JSON envelope and the fields the app sends
/// that this device ignores (`smartass`).
const CHAT_BODY_BYTES: usize = 512;

/// SAFETY: `req` is a live IDF request pointer valid for the call; nothing
/// derived from it is retained.
unsafe extern "C" fn chat_post_handler(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    chat_post_impl(req)
}

/// SAFETY: as above.
unsafe extern "C" fn chat_get_handler(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    chat_get_impl(req)
}

/// SAFETY: as above.
unsafe extern "C" fn coach_get_handler(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    coach_get_impl(req)
}

/// SAFETY: `req` is live for the call; `user_ctx` is a scalar this module set
/// at registration. Nothing derived from `req` is retained.
unsafe extern "C" fn config_post_handler(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    config_post_impl(req, (*req).user_ctx as usize)
}

fn chat_post_impl(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    let mut body = [0u8; CHAT_BODY_BYTES];
    let Some(n) = read_body_into(req, &mut body) else {
        return sys::ESP_OK; // already answered
    };
    let mut msg = [0u8; req::MSG_BYTES];
    let Some(len) = parse_key_str(&body[..n], b"message", &mut msg) else {
        return respond(
            req,
            c"400 Bad Request",
            br#"{"ok":false,"error":"missing message"}"#,
        );
    };
    let Ok(text) = core::str::from_utf8(&msg[..len]) else {
        return respond(
            req,
            c"400 Bad Request",
            br#"{"ok":false,"error":"message is not valid utf-8"}"#,
        );
    };

    // `configured()` takes CONFIG ONCE: `lock(&CONFIG).key... &&
    // key_allowed(lock(&CONFIG).url...)` took the same non-reentrant mutex
    // twice in one expression, a self-deadlock on the httpd worker, which is
    // every request on the device including Stop.
    let turn = match enqueue(Job::Chat, text, "") {
        Ok(t) => t,
        Err(Refused::Unconfigured) => {
            return respond(
                req,
                c"200 OK",
                br#"{"text":"The coach is not set up on this machine yet.","actions":[],"pending":false,"turn":0}"#,
            )
        }
        Err(Refused::Busy) => {
            // ONE turn in flight, by construction (see `enqueue`).
            return respond(
                req,
                c"429 Too Many Requests",
                br#"{"ok":false,"text":"I am still working on the last one.","actions":[]}"#,
            )
        }
    };

    // AND THAT IS THE WHOLE HANDLER. The worker is free from here; the round
    // trip runs on the coach task and the answer arrives on `/ws` (and at
    // `GET /api/chat`).
    let mut out = [0u8; 256];
    let n = render_pending(&mut out, turn);
    respond(req, c"202 Accepted", &out[..n])
}

/// What an UNCHANGED client is told while the answer is still being fetched.
///
/// NOT AN EMPTY STRING, and the reason is measured rather than aesthetic:
/// `ChatSheet.kt:56-57` does `onToast(res.text.ifBlank { "No response" })`, and
/// Retrofit treats 202 as success and decodes the body — so an empty `text`
/// made every single coach message on this device toast the words "No
/// response". A user reads that as a broken feature, not a slow one. Until
/// bead `precor-9_3x-lsx` teaches the app the `coach` frame, a non-blank
/// placeholder degrades the unchanged app to a WAIT instead of to an ERROR,
/// and it costs nothing on the Pi (which answers 200 with the real text and
/// never sends this body).
const PENDING_TEXT: &str = "Thinking...";

/// The pending answer, in the shape the app already decodes.
///
/// `text` and `actions` are what `ChatResponse` requires (both have kotlinx
/// defaults, so their presence is belt and braces); `pending` and `turn` are
/// additions an existing client ignores under `ignoreUnknownKeys`.
fn render_pending(out: &mut [u8; 256], turn: u32) -> usize {
    let mut s: FixedStr<256> = FixedStr::new();
    s.push_str(r#"{"text":""#);
    s.push_str(PENDING_TEXT);
    s.push_str(r#"","actions":[],"pending":true,"turn":"#);
    s.push_i64(turn as i64);
    s.push_str("}");
    let b = s.as_bytes();
    out[..b.len()].copy_from_slice(b);
    b.len()
}

/// The rendered `GET /api/chat` body (and the `/ws` coach frame).
///
/// SIZED BY ARITHMETIC AND ASSERTED, because `render_reply` writes into a
/// `FixedStr` of this size and `FixedStr::push_str` saturates SILENTLY — so an
/// undersized buffer here does not overflow, it emits a body that stops
/// mid-token. `req::REQ_BYTES` has had exactly this assertion since the
/// request builder was written; this one was missing, and the worst case had
/// 23 bytes of margin nobody had counted.
pub const REPLY_BODY_BYTES: usize = REPLY_BYTES + ACTIONS_BYTES + 96;

/// The punctuation `render_reply` writes around the two variable strings, with
/// the widest `lead` (`"type":"coach",` = 15) and a full-width `turn`.
const REPLY_FRAME_BYTES: usize = 1  // {
    + 15                            // lead
    + 8                             // "text":"
    + 13                            // ","actions":[
    + 9                             // ],"turn":
    + 10                            // u32 as decimal
    + 11                            // ,"pending":
    + 5                             // false
    + 1; // }

const _: () = assert!(
    REPLY_BODY_BYTES >= REPLY_BYTES + ACTIONS_BYTES + REPLY_FRAME_BYTES,
    "REPLY_BODY_BYTES no longer holds a full-width reply plus the frame around \
     it — render_reply would silently truncate a /ws frame into malformed JSON"
);

/// The published answer, in the shape `POST /api/chat` on the Pi returns.
///
/// `lead` is inserted right after the opening brace, which is how the `/ws`
/// frame gets its `"type":"coach"` without a second renderer. One rendering for
/// both surfaces, so the socket and the endpoint cannot drift apart.
///
/// `busy()` is read BEFORE the REPLY lock is taken. Nesting REPLY inside
/// MAILBOX (or the reverse) would be a lock-order pair with no reason to exist,
/// and `std::sync::Mutex` is not reentrant — the cheapest fix is to not do it.
/// Returns the turn it rendered, read under the same lock as the text.
fn render_reply(out: &mut FixedStr<{ REPLY_BODY_BYTES }>, lead: &str) -> u32 {
    let pending = busy();
    let r = lock(&REPLY);
    out.clear();
    out.push_str("{");
    out.push_str(lead);
    out.push_str(r#""text":""#);
    out.push_str(r.text.as_str());
    out.push_str(r#"","actions":["#);
    out.push_str(r.actions.as_str());
    out.push_str(r#"],"turn":"#);
    out.push_i64(r.turn as i64);
    out.push_str(r#","pending":"#);
    out.push_str(if pending { "true" } else { "false" });
    out.push_str("}");
    r.turn
}

fn chat_get_impl(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    if crate::net::api::reject_unexpected_body(req) {
        return sys::ESP_OK;
    }
    let mut body: FixedStr<{ REPLY_BODY_BYTES }> = FixedStr::new();
    let _ = render_reply(&mut body, "");
    respond(req, c"200 OK", body.as_bytes())
}

/// The `/ws` frame buffer. One `FixedStr`, sized like the endpoint body plus
/// the `type` every frame on that socket carries.
pub const WS_FRAME_BUF: usize = REPLY_BODY_BYTES;

/// Render the coach frame: (the turn it carries, its length), or (0, 0) if
/// nothing has been answered yet. The turn is read with the text, so a
/// delivery mark always names the turn on the wire (codex, bd wxcs).
pub fn render_ws(out: &mut FixedStr<{ WS_FRAME_BUF }>) -> (u32, usize) {
    if published_turn() == 0 {
        return (0, 0);
    }
    let turn = render_reply(out, r#""type":"coach","#);
    (turn, out.len())
}

/// The turn number of the published reply. `net::session` pushes a coach frame
/// only when this CHANGES, so a completed answer is delivered once rather than
/// every second forever.
pub fn published_turn() -> u32 {
    lock(&REPLY).turn
}

fn coach_get_impl(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    if crate::net::api::reject_unexpected_body(req) {
        return sys::ESP_OK;
    }
    let cfg = lock(&CONFIG);
    let mut s: FixedStr<192> = FixedStr::new();
    // WHETHER, NEVER WHAT. No prefix, no length, no fingerprint of the key.
    s.push_str(r#"{"ok":true,"configured":"#);
    s.push_str(if cfg.key.is_empty() { "false" } else { "true" });
    s.push_str(r#","endpoint_pinned":"#);
    s.push_str(if key_allowed(cfg.url.as_str()) {
        "true"
    } else {
        "false"
    });
    s.push_str(r#","busy":"#);
    drop(cfg);
    s.push_str(if busy() { "true" } else { "false" });
    s.push_str(r#","turn":"#);
    s.push_i64(published_turn() as i64);
    s.push_str("}");
    respond(req, c"200 OK", s.as_bytes())
}

const V_KEY: usize = 0;
const V_URL: usize = 1;

fn config_post_impl(req: *mut sys::httpd_req_t, verb: usize) -> sys::esp_err_t {
    let mut body = [0u8; CHAT_BODY_BYTES];
    let Some(n) = read_body_into(req, &mut body) else {
        return sys::ESP_OK;
    };
    let mut val = [0u8; MAX_URL];
    let field: &[u8] = if verb == V_KEY { b"key" } else { b"url" };
    let Some(len) = parse_key_str(&body[..n], field, &mut val) else {
        return respond(
            req,
            c"400 Bad Request",
            br#"{"ok":false,"error":"missing value"}"#,
        );
    };
    let Ok(text) = core::str::from_utf8(&val[..len]) else {
        return respond(
            req,
            c"400 Bad Request",
            br#"{"ok":false,"error":"value is not valid utf-8"}"#,
        );
    };

    if verb == V_KEY {
        if text.len() >= MAX_KEY {
            return respond(
                req,
                c"400 Bad Request",
                br#"{"ok":false,"error":"key too long"}"#,
            );
        }
        let ok = store(NVS_KEY_API, text);
        if ok {
            lock(&CONFIG).key = FixedStr::from_str_truncating(text);
            invalidate_token();
        }
        // NOTHING ABOUT THE VALUE IS RETURNED OR LOGGED — not an echo, not a
        // length, not a masked prefix.
        return respond(
            req,
            if ok {
                c"200 OK"
            } else {
                c"500 Internal Server Error"
            },
            if ok {
                br#"{"ok":true,"configured":true}"#
            } else {
                br#"{"ok":false,"error":"could not store the key"}"#
            },
        );
    }

    if text.len() >= MAX_URL {
        return respond(
            req,
            c"400 Bad Request",
            br#"{"ok":false,"error":"url too long"}"#,
        );
    }
    let ok = store(NVS_KEY_URL, text);
    if ok {
        lock(&CONFIG).url = FixedStr::from_str_truncating(text);
        invalidate_token();
    }
    let pinned = key_allowed(text);
    // SAYS WHETHER THE KEY WILL BE SENT, because that is the consequence the
    // operator needs to see and it says nothing about the key itself.
    logi!(
        "coach: endpoint set, key will {}be sent",
        if pinned { "" } else { "NOT " }
    );
    respond(
        req,
        if ok {
            c"200 OK"
        } else {
            c"500 Internal Server Error"
        },
        if !ok {
            br#"{"ok":false,"error":"could not store the endpoint"}"#
        } else if pinned {
            br#"{"ok":true,"endpoint_pinned":true}"#
        } else {
            br#"{"ok":true,"endpoint_pinned":false}"#
        },
    )
}

// ---------------------------------------------------------------------------
// The voice surface: GET /api/config, POST /api/tool,
// POST /api/voice/extract-intent, POST /api/program/generate.
// ---------------------------------------------------------------------------

/// SAFETY: `req` is a live IDF request pointer valid for the call; nothing
/// derived from it is retained.
unsafe extern "C" fn app_config_handler(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    app_config_impl(req)
}

/// SAFETY: as above.
unsafe extern "C" fn tool_handler(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    tool_impl(req)
}

/// SAFETY: as above.
unsafe extern "C" fn extract_handler(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    extract_impl(req)
}

/// SAFETY: as above.
unsafe extern "C" fn generate_handler(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    generate_impl(req)
}

/// Bytes the mbedtls record layer may use under `respond`, as `net::program`
/// and `net::gpx` reserve it.
const CONFIG_MBEDTLS_HEADROOM_BYTES: usize = 4096;

// The `GET /api/config` body is built ON THE HTTPD STACK, not in a static.
// That stack is already sized for the deepest handler (`HTTPD_STACK_BYTES`,
// ~10 KB of frames under ~10 KB of margin) and only one handler runs on it at
// a time, so a 3.4 KB frame here costs nothing extra. A static cost 3,460 B of
// internal RAM for the whole boot, and statics are what pushed BLE out of
// heap on board 1 (tools/check_ram_budget.py).
const _: () = assert!(
    coach_core::render::CONFIG_BYTES + CONFIG_MBEDTLS_HEADROOM_BYTES
        < crate::net::http::HTTPD_STACK_BYTES as usize,
    "the GET /api/config body no longer fits the httpd task stack"
);

const _: () = assert!(
    CHAT_MODEL.len() <= coach_core::render::MODEL_ID_BYTES
        && LIVE_MODEL.len() <= coach_core::render::MODEL_ID_BYTES
        && LIVE_VOICE.len() <= coach_core::render::VOICE_BYTES,
    "a model id or voice outgrew the /api/config body's derivation"
);

/// `GET /api/config` — what the voice client needs to open Gemini Live.
///
/// WAITS FOR NOTHING. The token is whatever the coach task already minted;
/// when none is fresh this answers `""` with `token_pending:true` and the
/// coach mints one for the next fetch (see [`TOKEN_WARM`]). The DEVICE KEY is
/// never in this body: `render::config` is not given it.
fn app_config_impl(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    if crate::net::api::reject_unexpected_body(req) {
        return sys::ESP_OK;
    }
    let mut token: FixedStr<{ coach_core::token::TOKEN_BYTES }> = FixedStr::new();
    let ready = configured();
    if ready {
        take_token(crate::CTX.clock.now(), &mut token);
    }
    let mut out: FixedStr<{ coach_core::render::CONFIG_BYTES }> = FixedStr::new();
    coach_core::render::config(
        &mut out,
        token.as_str(),
        ready && token.is_empty(),
        CHAT_MODEL,
        LIVE_MODEL,
        LIVE_VOICE,
    );
    respond(req, c"200 OK", out.as_bytes())
}

/// Largest `POST /api/tool` body: a 192-byte `args` object, the name, and a
/// free-text `context` the device reads past.
const TOOL_BODY_BYTES: usize = 1024;

/// `POST /api/tool` — one tool call from the voice client, the Pi's
/// `_exec_fn`: parse, [`validate`] (the same gate and the same clamps as a
/// model reply — out-of-range speed CLAMPS to 12 mph), then the same
/// [`apply`] the coach task uses. Motion therefore goes through
/// `program::route_motion` with the epoch fence; Stop through `drive_stop`.
///
/// Applied HERE, on the httpd worker: every branch of `apply` is a
/// microseconds-long locked transaction, like the program endpoints. The one
/// call that is a network round trip, `generate_workout`, is queued for the
/// coach task instead and answers 202.
///
/// `context` (why the client called it) is NOT logged or stored: it is the
/// user's words.
fn tool_impl(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    // THE EPOCH THE REQUEST ARRIVED IN, read before the body: a Stop (BLE, or
    // a console takeover) that lands while the body is still being received
    // makes this call stale rather than letting it command after the Stop.
    let accepted = {
        let g = lock(&crate::CTX.guarded);
        control::stop_epoch(&g)
    };
    let mut body = [0u8; TOOL_BODY_BYTES];
    let Some(n) = read_body_into(req, &mut body) else {
        return sys::ESP_OK; // already answered
    };
    let call = match coach_core::tool::call_from_request(&body[..n]) {
        Ok(c) => c,
        Err(coach_core::Reject::MissingArg) => {
            return respond(
                req,
                c"400 Bad Request",
                br#"{"ok":false,"error":"missing tool name"}"#,
            )
        }
        Err(r) => return tool_answer(req, c"200 OK", false, r.message()),
    };
    let action = match validate(&call) {
        Ok(a) => a,
        Err(r) => return tool_answer(req, c"200 OK", false, r.message()),
    };
    if let Action::GenerateWorkout(d) = action {
        return match enqueue(Job::Generate, d.as_str(), "") {
            Ok(_) => tool_answer(
                req,
                c"202 Accepted",
                true,
                "building a workout; it will be loaded when it is ready",
            ),
            Err(Refused::Busy) => tool_answer(
                req,
                c"200 OK",
                false,
                "the coach is busy with another request; try again",
            ),
            Err(Refused::Unconfigured) => tool_answer(
                req,
                c"200 OK",
                false,
                "the coach is not set up on this machine yet",
            ),
        };
    }
    // Fenced on the arrival epoch above: a Stop since then wins.
    let mut result: FixedStr<{ coach_core::render::RESULT_BYTES }> = FixedStr::new();
    describe(&action, &mut result);
    let refused = apply(&action, accepted);
    crate::net::ws::request_push();
    match refused {
        Some(why) => tool_answer(req, c"200 OK", false, why),
        None => tool_answer(req, c"200 OK", true, result.as_str()),
    }
}

/// `{"ok":true,"result":"..."}` or `{"ok":false,"error":"..."}` — the Pi's
/// `/api/tool` shape, which `FunctionBridge` reads.
fn tool_answer(
    req: *mut sys::httpd_req_t,
    status: &core::ffi::CStr,
    ok: bool,
    text: &str,
) -> sys::esp_err_t {
    let mut s: FixedStr<256> = FixedStr::new();
    s.push_str(if ok {
        r#"{"ok":true,"result":""#
    } else {
        r#"{"ok":false,"error":""#
    });
    for b in text.bytes().take(192) {
        s.push_byte(coach_core::tool::sanitise(b));
    }
    s.push_str(r#""}"#);
    respond(req, status, s.as_bytes())
}

/// Largest extract-intent body: the narration (cut to `req::JOB_BYTES` at
/// ingest, not refused) and the `already_executed` list.
const EXTRACT_BODY_BYTES: usize = 2048;

/// `POST /api/voice/extract-intent` — the voice fallback for a Live turn that
/// narrated a change instead of calling the tool.
///
/// QUEUED, answered 202: recovering the intent is a model call, and the
/// httpd worker waits for nothing. The extracted calls are validated,
/// fenced and applied on the coach task exactly like a chat reply's, and the
/// result arrives as a `coach` frame on `/ws` (and at `GET /api/chat`) under
/// the returned `turn`. The 202 body is `ExtractIntentResponse`'s shape
/// (`actions`, `text`), so an unchanged client decodes it.
fn extract_impl(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    // A static would serve as well; 2 KB on the 20 KB httpd stack is inside
    // `HTTPD_STACK_BYTES`'s stated headroom and keeps this handler simple.
    let mut body = [0u8; EXTRACT_BODY_BYTES];
    let Some(n) = read_body_into(req, &mut body) else {
        return sys::ESP_OK;
    };
    let mut text: FixedStr<{ req::JOB_BYTES }> = FixedStr::new();
    if !coach_core::json::string_member(&body[..n], b"text", &mut text) || text.is_empty() {
        return respond(
            req,
            c"400 Bad Request",
            br#"{"actions":[],"text":"","error":"missing text"}"#,
        );
    }
    let mut already: FixedStr<{ req::ALREADY_BYTES }> = FixedStr::new();
    req::already_executed(&body[..n], &mut already);
    match enqueue(Job::Extract, text.as_str(), already.as_str()) {
        Ok(turn) => {
            let mut s: FixedStr<96> = FixedStr::new();
            s.push_str(r#"{"actions":[],"text":"","pending":true,"turn":"#);
            s.push_i64(turn as i64);
            s.push_str("}");
            respond(req, c"202 Accepted", s.as_bytes())
        }
        Err(Refused::Busy) => respond(
            req,
            c"429 Too Many Requests",
            br#"{"actions":[],"text":"I am still working on the last one."}"#,
        ),
        Err(Refused::Unconfigured) => respond(
            req,
            c"200 OK",
            br#"{"actions":[],"text":"The coach is not set up on this machine yet."}"#,
        ),
    }
}

/// `POST /api/program/generate` — `{"prompt":"..."}`, the Pi's
/// `generate_program` + load. QUEUED and answered 202 for the same reason as
/// everything else here; the workout is LOADED (not started) through the same
/// path as the coach's `generate_workout`, so it shows up in the `program`
/// frame, in history, and as a `coach` frame under the returned `turn`.
fn generate_impl(req: *mut sys::httpd_req_t) -> sys::esp_err_t {
    let mut body = [0u8; CHAT_BODY_BYTES];
    let Some(n) = read_body_into(req, &mut body) else {
        return sys::ESP_OK;
    };
    let mut prompt: FixedStr<{ coach_core::tool::DESC_BYTES }> = FixedStr::new();
    if !coach_core::json::string_member(&body[..n], b"prompt", &mut prompt) || prompt.is_empty() {
        return respond(
            req,
            c"400 Bad Request",
            br#"{"ok":false,"error":"missing prompt"}"#,
        );
    }
    match enqueue(Job::Generate, prompt.as_str(), "") {
        Ok(turn) => {
            let mut s: FixedStr<64> = FixedStr::new();
            s.push_str(r#"{"ok":true,"pending":true,"turn":"#);
            s.push_i64(turn as i64);
            s.push_str("}");
            respond(req, c"202 Accepted", s.as_bytes())
        }
        Err(Refused::Busy) => respond(
            req,
            c"429 Too Many Requests",
            br#"{"ok":false,"error":"the coach is busy with another request"}"#,
        ),
        Err(Refused::Unconfigured) => respond(
            req,
            c"200 OK",
            br#"{"ok":false,"error":"the coach is not set up on this machine yet"}"#,
        ),
    }
}

/// Register the coach routes on an already-started server.
pub fn register(handle: sys::httpd_handle_t) -> Result<(), sys::esp_err_t> {
    // SAFETY: a type alias only. IDF handlers are `unsafe extern "C"` by
    // signature; naming that type lets the table below hold them uniformly and
    // introduces no unsafe operation of its own.
    type H = unsafe extern "C" fn(*mut sys::httpd_req_t) -> sys::esp_err_t;
    let routes: [(&core::ffi::CStr, u32, H, usize); 9] = [
        (
            c"/api/chat",
            sys::http_method_HTTP_POST,
            chat_post_handler,
            usize::MAX,
        ),
        (
            c"/api/chat",
            sys::http_method_HTTP_GET,
            chat_get_handler,
            usize::MAX,
        ),
        (
            c"/api/coach",
            sys::http_method_HTTP_GET,
            coach_get_handler,
            usize::MAX,
        ),
        (
            c"/api/coach/key",
            sys::http_method_HTTP_POST,
            config_post_handler,
            V_KEY,
        ),
        (
            c"/api/coach/url",
            sys::http_method_HTTP_POST,
            config_post_handler,
            V_URL,
        ),
        // The voice surface (Pi-parity WP-F).
        (
            c"/api/config",
            sys::http_method_HTTP_GET,
            app_config_handler,
            usize::MAX,
        ),
        (
            c"/api/tool",
            sys::http_method_HTTP_POST,
            tool_handler,
            usize::MAX,
        ),
        (
            c"/api/voice/extract-intent",
            sys::http_method_HTTP_POST,
            extract_handler,
            usize::MAX,
        ),
        (
            c"/api/program/generate",
            sys::http_method_HTTP_POST,
            generate_handler,
            usize::MAX,
        ),
    ];
    for (path, method, handler, ctx) in routes {
        let uri = sys::httpd_uri_t {
            uri: path.as_ptr(),
            method,
            handler: Some(handler),
            user_ctx: if ctx == usize::MAX {
                core::ptr::null_mut()
            } else {
                ctx as *mut core::ffi::c_void
            },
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
