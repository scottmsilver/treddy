//! Connection time bounds for the ONE httpd worker (bd sweep root R7).
//!
//! IDF runs every socket of the app-facing server on a single task, and the
//! Stop button is behind that task. Two things could keep it from ever reaching
//! Stop, and this module holds the decisions for both. The firmware side
//! (`esp32tap::net::http`) owns the sockets; everything here is plain integers
//! so it can be tested on the host.
//!
//! # 1. A peer that sends slowly holds the worker (sweep M3, M7, L9b)
//!
//! A per-recv timeout cannot bound a peer that answers every recv. One byte
//! every 0.9 s never trips a 1 s `SO_RCVTIMEO`, and mbedtls's record reader
//! loops on raw reads without returning to anyone. A dribbled ClientHello held
//! the worker for hours, a dribbled header block for ~15 min, a dribbled WS
//! frame for ~8 min, and a slow reader of a 50 KB list for minutes.
//!
//! The firmware therefore runs every TLS socket non-blocking and waits itself.
//! Each wait is checked against two numbers. [`SILENCE_US`] is the longest
//! silence tolerated inside one call, which is the old per-recv timeout.
//! [`PHASE_BUDGET_US`] is the longest a run of I/O on one session may last end
//! to end. The run is called a PHASE here.
//!
//! WHERE A PHASE BEGINS is the part that needs care, because httpd gives no
//! "request started" hook. A phase begins at the first I/O after a gap of at
//! least [`PHASE_GAP_US`] since that session's last I/O returned. The peer
//! cannot create such a gap. Its slowness happens INSIDE a call, as waiting,
//! and successive calls inside one header parse, frame read or chunked
//! response follow each other within microseconds. Only the server's own work
//! between calls can open a gap: a handler doing a flash write, the return to
//! `select` between requests, the 1 s between WebSocket pushes. Each of those
//! starts a fresh, bounded phase.
//!
//! A recv that follows a send also begins a phase. That is the next request
//! on a keep-alive session (a client fetching three lists back to back must
//! get three budgets, not one), or IDF purging an unread body after the
//! response. The peer cannot alternate the two inside one request either:
//! httpd reads a request, answers it and returns to `select`, so one request
//! costs at most two phases (its own, and the purge after it).
//!
//! Once a phase overruns, the session is DOOMED. Every later call on it fails
//! at once, so a gap opened by our own processing can never give a slow peer a
//! second budget.
//!
//! # 2. Idle sessions fill the table (sweep H6)
//!
//! `max_open_sockets` was 4 then (it is `net::http::MAX_SESSIONS`, 8, now)
//! and LRU purge is off, so the app's /ws is never evicted to admit a burst.
//! But nothing ever closed an idle keep-alive session either. Four of them (a
//! hostile peer, or the stale sockets a Wi-Fi blip leaves behind) took every
//! slot. httpd then stopped selecting on the
//! listener, and Stop sat in the TCP backlog until the client gave up.
//!
//! [`reap`] decides, once a second, which sessions to close. It NEVER picks a
//! WebSocket.
//!
//! SCOPE: this closes the BENIGN form (stale or quiet sessions). A peer that
//! keeps 3-4 sessions busy (a request every 0.4 s) is never idle for
//! [`FULL_EVICT_IDLE_US`] and is never reaped, so Stop can still wait
//! unaccepted. Hostile LAN peers are out of model for H6 by owner decision,
//! tracked under the no-auth item precor-9_3x-ds4: an unauthenticated LAN
//! peer can already POST /api/speed.

/// The longest one call may wait with no progress, in microseconds.
///
/// The old `recv_wait_timeout`/`send_wait_timeout` (1 s), unchanged: a peer
/// that goes completely quiet for this long is dropped, as before.
pub const SILENCE_US: i64 = 1_000_000;

/// The longest a phase may last end to end, in microseconds.
///
/// It is above the body reader's own 2.5 s `Deadline` (`net::api`). That
/// deadline still fires first on a dribbled body and answers 408 as it always
/// did. This bound sits behind it and covers everything the body deadline
/// never reached: the handshake, the header block, a WebSocket frame, the
/// response and IDF's purge of an unread body.
///
/// A healthy LAN client finishes any of those in milliseconds. A 50 KB list
/// over Wi-Fi takes well under a second.
pub const PHASE_BUDGET_US: i64 = 3_000_000;

/// The TLS handshake's end-to-end budget, in microseconds.
///
/// The handshake is a phase like any other, with one difference: once the
/// peer has sent any byte its waits tolerate silence for the whole budget
/// ([`handshake_silence_us`], bd 5mue).
pub const HANDSHAKE_BUDGET_US: i64 = PHASE_BUDGET_US;

/// A gap of at least this long between two calls on one session starts a new
/// phase, in microseconds. See the module header for why a peer cannot open one.
pub const PHASE_GAP_US: i64 = 250_000;

/// A non-WebSocket session idle this long is closed, whatever the table holds.
///
/// It matches the app's own pool (OkHttp keeps idle lanes for 30 s;
/// kotlin `AppModule.withinDeviceSocketBudget`), so a healthy app never
/// reaches it. It bounds the heap that peers who never come back can hold.
pub const IDLE_REAP_US: i64 = 30_000_000;

/// When the table is FULL, a non-WebSocket session idle at least this long is
/// closed to make room, in microseconds.
///
/// A full table is the only state in which httpd stops accepting, so it is the
/// only state in which an idle session costs anyone anything. One second is
/// long enough that a session still mid-burst is not cut between two requests.
pub const FULL_EVICT_IDLE_US: i64 = 1_000_000;

/// Per-session I/O bookkeeping. Times are microseconds on any monotonic clock.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct IoClock {
    phase_start: i64,
    last_exit: i64,
    last_io: Option<Io>,
    doomed: bool,
}

/// Which way one call moves bytes.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Io {
    Recv,
    Send,
}

/// What a call should do after a wait came back with nothing ready.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Timeout {
    /// The peer was silent for [`SILENCE_US`]. Fail this call, as the old
    /// per-recv timeout did.
    Silence,
    /// The phase ran out. Fail this call and doom the session.
    Expired,
}

impl IoClock {
    /// A session whose TLS handshake has just finished at `now`.
    pub const fn opened(now: i64) -> IoClock {
        // `phase_start` far in the past: the first call after the handshake
        // always opens its own phase (see `enter`), because `last_exit` is the
        // handshake's end and the gap test is measured from there only once a
        // call has run. The handshake had its own budget.
        IoClock { phase_start: i64::MIN, last_exit: now, last_io: None, doomed: false }
    }

    /// Start one call at `now`. Returns the phase deadline, or `None` if the
    /// session is doomed and the call must fail without touching the socket.
    ///
    /// A new phase begins on the first call after the handshake, after a gap
    /// of [`PHASE_GAP_US`], or on a recv that follows a send: the next request
    /// on a keep-alive session, or IDF purging an unread body after the
    /// response. A send never opens a phase by itself, so a response stays in
    /// its request's phase however it is chunked.
    ///
    /// A call that starts after its phase's deadline dooms the session too.
    /// Waits are where a slow peer is normally caught, but a call that never
    /// has to wait must not outlive the budget either.
    pub fn enter(&mut self, now: i64, io: Io) -> Option<i64> {
        if self.doomed {
            return None;
        }
        let gap = now.saturating_sub(self.last_exit) >= PHASE_GAP_US;
        let next_request = io == Io::Recv && self.last_io == Some(Io::Send);
        if self.phase_start == i64::MIN || gap || next_request {
            self.phase_start = now;
        }
        self.last_io = Some(io);
        let deadline = self.phase_start.saturating_add(PHASE_BUDGET_US);
        if now >= deadline {
            self.doomed = true;
            return None;
        }
        Some(deadline)
    }

    /// Finish one call at `now`.
    pub fn exit(&mut self, now: i64) {
        self.last_exit = now;
    }

    /// Mark the session dead: every later [`IoClock::enter`] returns `None`.
    pub fn doom(&mut self) {
        self.doomed = true;
    }

    pub const fn doomed(&self) -> bool {
        self.doomed
    }

    /// How long the session has been idle at `now`, measured from the last
    /// call that returned.
    pub const fn idle(&self, now: i64) -> i64 {
        now.saturating_sub(self.last_exit)
    }
}

/// How long the next wait may last, in whole milliseconds rounded up. `None`
/// means the phase is already over and the call must not wait at all.
pub fn wait_ms(now: i64, deadline: i64) -> Option<i32> {
    wait_ms_within(now, deadline, SILENCE_US)
}

/// The longest silence tolerated inside the TLS handshake once it is under
/// way: the whole budget (bd 5mue). See [`handshake_silence_us`].
///
/// Not [`SILENCE_US`]. The handshake's waits begin as soon as OUR flight is
/// handed to lwIP, not when the client has it: Nagle, Wi-Fi power save and a
/// retransmission all land inside that wait, and on board 1 about half of
/// ship_check's fresh connections were refused "client silent" with the client
/// alive (Python then saw close_notify before any response). The worker bound
/// is unchanged: [`HANDSHAKE_BUDGET_US`] already allowed a handshake that keeps
/// trickling to hold the worker this long; a silent one may now too, and no
/// longer.
pub const HANDSHAKE_SILENCE_US: i64 = HANDSHAKE_BUDGET_US;

/// The silence one handshake wait may last, given whether the peer has sent
/// any byte of the handshake yet (`underway`).
///
/// A peer that has sent NOTHING gets one [`SILENCE_US`]: a client sends its
/// ClientHello the moment it connects, so one still silent a second later is
/// an idle socket or a scanner, and N of them cost the worker N seconds.
///
/// ONCE IT HAS SPOKEN, [`HANDSHAKE_SILENCE_US`], including in the middle of
/// its ClientHello. A ClientHello larger than one segment (a post-quantum key
/// share is ~1.2 KB on its own) whose second segment is lost reaches the
/// device only at the client's retransmission, and gating the patience on the
/// SERVER's flight instead refused that live client at 1 s. Gating on the
/// flight buys nothing against a hostile peer: a complete ClientHello is
/// trivial to send and earns the same budget, and a dribbler already held it.
pub const fn handshake_silence_us(underway: bool) -> i64 {
    if underway {
        HANDSHAKE_SILENCE_US
    } else {
        SILENCE_US
    }
}

/// The two places a TLS 1.2 ECDHE-ECDSA server does its ECC (bd 5mue).
///
/// IDENTIFIED BY THE HANDSHAKE'S OWN STATE, not guessed from timing (codex):
/// the caller names the step from mbedtls's state at the transport call that
/// ENDS the gap. Since the software-AES decision (dn53) every gap of ours is
/// credited, not only these two ([`HandshakeClock`]); the step names what the
/// gap was for, and the test image's injected work lands at the first.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum HsWork {
    /// Nothing of ours to credit: the gap is the peer's.
    None,
    /// The ServerKeyExchange's first write: the gap before it is the
    /// ephemeral key and its signature, and nothing else (the Certificate
    /// before it was written and flushed by the call before).
    ServerKeyExchange,
    /// The first read after the ClientKeyExchange: the gap before it is that
    /// message's point check, the shared secret and the key derivation.
    ClientKeyExchange,
}

/// The most of our own work one handshake may credit, in total.
///
/// The peer can make us work (it picks the curve, and every record it sends is
/// ours to parse and decrypt), so the credit is bounded by construction and
/// anything over it is charged to the peer. 1.5 s is the bound the two capped
/// ECC steps had before (2 x 750 ms), so the worker bound is unchanged.
///
/// THE WORKER'S DEADLINE IS THEREFORE AT MOST [`HANDSHAKE_BUDGET_US`] +
/// [`WORK_CREDIT_MAX_US`] after the handshake starts, and the peer's own time
/// in it (waits inside our transport calls) at most [`HANDSHAKE_BUDGET_US`].
pub const WORK_CREDIT_MAX_US: i64 = 1_500_000;

/// The handshake's clock (bd 5mue): the PEER gets [`HANDSHAKE_BUDGET_US`] of
/// the worker, and our own work is not charged to it.
///
/// It was charged: the budget ran from accept, so on board 1, whose software
/// P-256 and Wi-Fi already take about a second of a fresh connection, a
/// client a little slow on top was refused "over budget". The deadline then
/// moved out by the two ECC steps only, and with software AES (dn53) the
/// rest of our work (record AES, DRBG, parsing) was still charged: QEMU
/// "1275 ms our own work, 750 ms of it credited", a live client refused at
/// 3780 ms. ALL OF IT IS OURS: one call runs the whole handshake and the
/// transport callbacks do every wait, so the time BETWEEN two callbacks is
/// our CPU (or a task that preempted ours), never the peer's. Every such gap
/// is credited, up to [`WORK_CREDIT_MAX_US`] in total.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct HandshakeClock {
    start: i64,
    last_exit: Option<i64>,
    credit: i64,
}

impl HandshakeClock {
    /// A handshake starting at `now`.
    pub const fn start(now: i64) -> HandshakeClock {
        HandshakeClock { start: now, last_exit: None, credit: 0 }
    }

    /// A transport call begins at `now`, ending a gap of our work (`_work`
    /// names which, [`HsWork`]): credit the gap, up to [`WORK_CREDIT_MAX_US`]
    /// in all, and return the deadline this call is held to. The first call
    /// has no gap before it.
    pub fn enter(&mut self, now: i64, _work: HsWork) -> i64 {
        if let Some(last) = self.last_exit {
            let gap = now.saturating_sub(last).max(0);
            let room = WORK_CREDIT_MAX_US - self.credit;
            self.credit += if gap < room { gap } else { room };
        }
        self.deadline()
    }

    /// A transport call returned at `now`.
    pub fn exit(&mut self, now: i64) {
        self.last_exit = Some(now);
    }

    /// The deadline: the peer's budget from the start, plus our credited work.
    pub const fn deadline(&self) -> i64 {
        self.start.saturating_add(HANDSHAKE_BUDGET_US).saturating_add(self.credit)
    }

    /// How much of our own work has been credited, in microseconds.
    pub const fn credited(&self) -> i64 {
        self.credit
    }
}

/// [`wait_ms`] with an explicit silence bound: the handshake's is
/// [`HANDSHAKE_SILENCE_US`].
pub fn wait_ms_within(now: i64, deadline: i64, silence_us: i64) -> Option<i32> {
    let left = deadline.saturating_sub(now);
    if left <= 0 {
        return None;
    }
    let us = if left < silence_us { left } else { silence_us };
    // Rounded UP: a wait that ended a fraction of a millisecond before the
    // deadline would come back, find nothing ready and wait again for 0 ms,
    // which is a spin on the one worker.
    Some(((us + 999) / 1000) as i32)
}

/// Classify a wait that returned with nothing ready.
pub fn on_timeout(now: i64, deadline: i64) -> Timeout {
    if now >= deadline {
        Timeout::Expired
    } else {
        Timeout::Silence
    }
}

/// How long a WebSocket may go unheard before its app is presumed gone
/// (bd precor-9_3x-8hri), in microseconds.
///
/// `/ws` is what renews the app's 4 s manual lease, and an open socket is not
/// evidence of an app: one that vanishes without a FIN (power loss, out of
/// range) or stops reading stays open, so the lease was renewed for as long as
/// pushes still fit its send buffer. The device PINGs every `/ws` on each push
/// (about 1 Hz) and every stack the apps use answers (OkHttp, URLSession,
/// websocket-client; the Pi's uvicorn pings too), so a live app is heard about
/// once a second. One not heard from for this long renews nothing until it is
/// heard again. It is not closed for it: a live app back from a Wi-Fi gap
/// carries on without a reconnect.
///
/// AN ABSOLUTE EXPIRY, not "a PING left unanswered": if the device stops
/// pinging (its own pushes failing), a socket still expires, so nothing the
/// device fails to do can keep a silent client renewing.
///
/// DERIVED FROM [`APP_SILENCE_US`], the one number that says how long a
/// silent app keeps its run. Renewal (once per [`APP_RENEW_PERIOD_US`]) stops
/// at this window and the [`APP_LEASE_US`] lease then runs out, so the run
/// stops between [`APP_SILENCE_US`] and one renewal period later, counted from
/// when the app was last heard. A CLEAN leave (CLOSE, FIN, RST) is not silence:
/// the socket stops counting at once, renewal stops at the next tick, and the
/// run stops within the lease, as before the window grew.
pub const WS_HEARD_US: i64 = APP_SILENCE_US - APP_LEASE_US + APP_RENEW_PERIOD_US;

/// The window while bytes from the peer are WAITING unread on its socket (a
/// CLOSE, a FIN, an RST, or a PONG behind a busy worker): the window before the
/// owner's decision (codex). Only silence gets [`WS_HEARD_US`]. The single
/// httpd worker can sit ~3 s in another session's handshake before it reads a
/// clean close; without this, renewal would run on for the whole silence
/// window meanwhile and a clean leave would hold the belt longer than before.
/// A healthy app's PONG waits at most that long, so it never costs its run.
pub const WS_HEARD_UNREAD_US: i64 = 3_000_000;

/// How long an app that has gone SILENT (no PONG, no bytes, socket still open:
/// a Wi-Fi stall, a frozen app) keeps its manual run, counted from when it was
/// last heard: 10-11 s at the recorder's nominal 1 s tick (a tick the
/// recorder's own flash work delays moves the last renewal earlier, by that
/// delay). Owner decision 2026-11-30 ("longer window"): 10 s.
/// It was ~6-7 s (a 3 s heard window + the 4 s lease), and board 1's router
/// mDNS storms and modem sleep stall a healthy tablet's link for 3-12 s, which
/// held a walking user's belt at zero.
pub const APP_SILENCE_US: i64 = 10_000_000;

/// The app's manual lease and app-run deadman, which every renewal restarts.
/// MIRRORS `safety_core::safety::MANUAL_LEASE_US` (this crate does not depend
/// on safety_core); `esp32tap::control` asserts the two are equal at compile
/// time.
pub const APP_LEASE_US: i64 = 4_000_000;

/// How often the app's leases are renewed while it is heard: the session
/// recorder's tick (`esp32tap::net::session::TICK_MS`, asserted equal there).
pub const APP_RENEW_PERIOD_US: i64 = 1_000_000;

/// A WebSocket not heard from for this long is closed (load test, board 1:
/// eight /ws clients that read but never answer a PING halved Stop success).
/// Its app's lease lapsed before ([`WS_UNANSWERED_US`]), so closing it costs
/// no safety; a live app back from a longer Wi-Fi gap reconnects.
pub const WS_UNHEARD_REAP_US: i64 = 15_000_000;

/// A WebSocket unheard this long may be closed to make room (table full or
/// heap short), before any REST lane. Its last renewal was at most
/// [`WS_HEARD_US`] ago and lasts [`APP_LEASE_US`], so by now the lease it
/// renewed has run out: closing it never shortens a silent app's run. Not
/// [`WS_HEARD_US`] itself: a PING skipped by a push that ran out of budget, or
/// a PONG still in flight, must not cost a live app its socket (codex).
///
/// CLOSING A /ws NEVER TOUCHES A LEASE. It only stops renewal (the socket no
/// longer counts as heard); whatever lease is left runs out on its own clock.
pub const WS_UNANSWERED_US: i64 = WS_HEARD_US + APP_LEASE_US;

// The window's order, checked at compile time: renewal outlasts nothing the
// reaper does, and the reaper never closes a /ws whose lease could still run.
const _: () = assert!(WS_HEARD_US > 0 && WS_HEARD_US + APP_LEASE_US >= APP_SILENCE_US);
const _: () = assert!(WS_UNANSWERED_US >= APP_SILENCE_US && WS_UNHEARD_REAP_US > WS_UNANSWERED_US);


/// How long a `/ws` push may find the socket's send buffer still full of
/// earlier frames before the client counts as gone (bd wxcs).
///
/// It was effectively 1 s: one push that could not progress for a second
/// closed the socket. On board 1 that closed the app's healthy `/ws` about once
/// a minute — the board is a modem-sleeping station, the tablet saves power
/// too, and an ACK late by a second is ordinary there — and the walk lapsed
/// 3 s later. Now a push SKIPS a socket that cannot take more (no wait, so the
/// worker and Stop pay nothing) and only a socket that has taken nothing for
/// this long is closed. It equals [`WS_HEARD_US`]: a client that cannot absorb
/// for that long has also stopped being heard, so its lease is already lapsing,
/// and a link stall shorter than the silence window never closes the app's
/// /ws (which would cut its run to the lease).
pub const WS_STUCK_US: i64 = WS_HEARD_US;

/// After a push that went out but took longer than the push budget, how
/// long the next pushes to that socket are skipped (bd wxcs). It replaces
/// closing the socket: the client was slow, not gone, and one skipped tick is
/// what keeps it from costing the single worker (and Stop) again at once.
pub const WS_BACKOFF_US: i64 = 1_000_000;

/// One-shot `/ws` events a client must not miss because a push skipped it
/// (codex P2, bd wxcs): the coach's answer and `profile_changed`.
pub const EVENT_COACH: usize = 0;
pub const EVENT_PROFILE: usize = 1;
pub const EVENTS: usize = 2;

/// What a `/ws` push does with one socket.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum PushPlan {
    /// Push data (with PING) now.
    Send,
    /// Socket is writable, so send a PING-only record (no data, no wait):
    /// either it is backing off after a slow push, or the push as a whole has
    /// used its data budget (bd cuc5).
    PingOnly,
    /// Skip it this tick, without waiting: its send buffer is full.
    Skip,
    /// It has taken nothing for [`WS_STUCK_US`]: close it.
    Gone,
}

/// A `/ws` session's liveness and push state. See [`WS_HEARD_US`].
///
/// `heard` is full-width microseconds. The push stamps (`stuck`, `backoff`)
/// are MILLISECONDS in a wrapping `u32` with 0 for "none": one of these sits
/// in every slot of the firmware's static session table, whose RAM is
/// budgeted to the byte (`tools/check_ram_budget.py`), and both are revisited
/// every push, so they never age past seconds.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct WsLiveness {
    /// When the peer was last heard from, full-width MICROSECONDS (a wrapping
    /// stamp aliased a weeks-silent socket into a fresh one, codex), kept as
    /// two halves so the struct aligns to 4 and stays 20 bytes; 0 when the
    /// session is not (or no longer) an open WebSocket. See [`Self::heard_us`].
    heard: [u32; 2],
    /// Since when every push has found the send buffer full; 0 while pushes
    /// go through. See [`WS_STUCK_US`].
    stuck: u32,
    /// Pushes are skipped until this moment; 0 for none. See [`WS_BACKOFF_US`].
    backoff: u32,
    /// The newest event of each kind this client was sent (0: none).
    /// Low 16 bits (static RAM is budgeted to the byte and a u32 pair costs
    /// 8 B of padding in the session table): a mark aliases only an id 65536
    /// events later, i.e. after 65536 coach answers in one uptime.
    seen: [u16; EVENTS],
}

/// `now` (microseconds) as a nonzero wrapping millisecond stamp.
const fn stamp(now: i64) -> u32 {
    let ms = (now / 1000) as u32;
    if ms == 0 {
        1
    } else {
        ms
    }
}

/// Microseconds from stamp `then` to `now`, through the wrap.
const fn since(now: i64, then: u32) -> i64 {
    stamp(now).wrapping_sub(then) as i32 as i64 * 1000
}

impl WsLiveness {
    /// A session that is not a WebSocket (yet).
    pub const fn new() -> WsLiveness {
        WsLiveness { heard: [0; 2], stuck: 0, backoff: 0, seen: [0; EVENTS] }
    }

    /// [`Self::heard`] as microseconds (0: never).
    const fn heard_us(&self) -> i64 {
        ((self.heard[0] as u64) << 32 | self.heard[1] as u64) as i64
    }

    fn set_heard(&mut self, us: i64) {
        let v = us as u64;
        self.heard = [(v >> 32) as u32, v as u32];
    }

    /// The WebSocket handshake completed: the peer was just heard.
    pub fn opened(&mut self, now: i64) {
        self.set_heard(now.max(1));
    }

    /// Which events this client already counts as having (the newest of each
    /// kind delivered to anyone when it connected): it is owed only newer ones.
    pub fn start_events(&mut self, marks: [u32; EVENTS]) {
        for (s, m) in self.seen.iter_mut().zip(marks) {
            *s = m as u16;
        }
    }

    /// Whether event `id` of `kind` (0 = none) is still owed to this client.
    pub fn wants(&self, kind: usize, id: u32) -> bool {
        id != 0 && kind < EVENTS && self.seen[kind] != id as u16
    }

    /// Event `id` of `kind` went out to this client.
    pub fn delivered(&mut self, kind: usize, id: u32) {
        if kind < EVENTS {
            self.seen[kind] = id as u16;
        }
    }

    /// Whether this session is an open WebSocket.
    pub const fn is_open(&self) -> bool {
        self.heard_us() != 0
    }

    /// Whether every push since a moment has found the send buffer full.
    pub const fn is_stuck(&self) -> bool {
        self.stuck != 0
    }

    /// Bytes arrived from the peer. Does nothing for a session that is not an
    /// open WebSocket, so a closed one cannot be revived.
    pub fn heard(&mut self, now: i64) {
        if self.is_open() {
            self.set_heard(now.max(1));
        }
    }

    /// The peer left: a CLOSE, EOF, a reset, or a failed send.
    pub fn closed(&mut self) {
        self.heard = [0; 2];
        self.stuck = 0;
        self.backoff = 0;
    }

    /// How long since an open WebSocket's peer was heard; `None` when the
    /// session is not (or no longer) an open WebSocket.
    pub const fn unheard(&self, now: i64) -> Option<i64> {
        if self.is_open() {
            Some(now - self.heard_us())
        } else {
            None
        }
    }

    /// What a push does with this socket at `now`, given whether it has room
    /// (`writable`) and whether the push as a whole still has data-push budget
    /// (`data_budget`). Never waits: the caller polled.
    ///
    /// Every writable socket gets at least [`PushPlan::PingOnly`] on every
    /// push — even when backing off after a slow push or after an earlier slow
    /// socket spent the 500 ms data budget (bd cuc5) — so responsive clients
    /// stay heard at ~1 Hz and mute sockets cannot outlast the 11 s / 15 s
    /// rules.
    pub fn push_plan(&mut self, now: i64, writable: bool, data_budget: bool) -> PushPlan {
        if !writable {
            if self.stuck == 0 {
                self.stuck = stamp(now);
            }
            return if since(now, self.stuck) > WS_STUCK_US { PushPlan::Gone } else { PushPlan::Skip };
        }
        self.stuck = 0;
        if self.backoff != 0 && since(now, self.backoff) < 0 {
            return PushPlan::PingOnly;
        }
        self.backoff = 0;
        if !data_budget {
            return PushPlan::PingOnly;
        }
        PushPlan::Send
    }

    /// A push to this socket finished at `now`; `slow` when it took longer
    /// than the push budget. A slow push backs off; it never closes.
    pub fn pushed(&mut self, now: i64, slow: bool) {
        self.backoff = if slow { stamp(now + WS_BACKOFF_US) } else { 0 };
    }

    /// An open WebSocket heard from within [`WS_HEARD_US`] and not stuck past
    /// [`WS_STUCK_US`]. The second condition bounds renewal from the first
    /// blocked push by itself, whenever the push that closes the socket runs:
    /// a client that writes but never reads stays heard (codex, bd wxcs).
    pub const fn live(&self, now: i64) -> bool {
        self.live_unread(now, false)
    }

    /// [`Self::live`], told whether bytes from the peer are waiting unread on
    /// its socket right now (`unread`): then the window is
    /// [`WS_HEARD_UNREAD_US`], so a clean close the worker has not read yet
    /// stops renewal as early as it always did.
    pub const fn live_unread(&self, now: i64, unread: bool) -> bool {
        let window = if unread { WS_HEARD_UNREAD_US } else { WS_HEARD_US };
        // `stuck` is short-lived by construction: every push revisits it and
        // closes the socket once it passes the window, so its wrapping
        // millisecond stamp never ages anywhere near the 24-day alias.
        self.is_open() && now - self.heard_us() <= window && (self.stuck == 0 || since(now, self.stuck) <= WS_STUCK_US)
    }
}

/// One open session, as the reaper sees it.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Session {
    pub websocket: bool,
    pub idle_us: i64,
    pub doomed: bool,
    /// The session has carried a Stop or a Pause (the app's stop lane): it is
    /// never closed to make room, only for age or doom (bd 2ge4).
    pub stop_lane: bool,
    /// For a WebSocket, how long since its peer was last heard
    /// ([`WsLiveness::unheard`]); 0 for anything else.
    pub unheard_us: i64,
}

/// Which sessions to close this tick, as a bitmask over `sessions`' indices.
///
/// `capacity` is the server's `max_open_sockets`. Rules, in order:
///
/// 1. A WebSocket is never chosen for being idle or for room. The /ws is how
///    the app keeps its manual lease alive and how it sees the belt, and
///    evicting it is the bug the C++ tier shipped.
/// 2. A doomed session is chosen, WebSocket or not: its phase overran and it
///    can do nothing but fail.
/// 3. A session idle for [`IDLE_REAP_US`] is chosen, and a WebSocket
///    unheard for [`WS_UNHEARD_REAP_US`].
/// 4. If the sessions left would still fill the table, the longest-idle one
///    that has been idle for [`FULL_EVICT_IDLE_US`] is chosen as well, never a
///    stop lane ([`Session::stop_lane`]). One per tick is enough: it frees the
///    slot the next connection needs.
///
/// At most 32 sessions are considered (the mask's width); the server has 4.
pub fn reap(sessions: &[Session], capacity: usize) -> u32 {
    let mut mask = 0u32;
    let mut left = 0usize;
    for (i, s) in sessions.iter().enumerate().take(32) {
        if s.doomed || (!s.websocket && s.idle_us >= IDLE_REAP_US) || (s.websocket && s.unheard_us >= WS_UNHEARD_REAP_US) {
            mask |= 1 << i;
        } else {
            left += 1;
        }
    }
    if left >= capacity {
        if let Some(i) = room_victim(sessions, mask) {
            mask |= 1 << i;
        }
    }
    mask
}

/// The session to close to make room, one rule for the reaper and for
/// admission: the stalest WebSocket that has stopped answering (unheard for
/// [`WS_UNANSWERED_US`], so its app's lease has lapsed), else the longest-idle
/// REST lane idle at least [`FULL_EVICT_IDLE_US`]. Never a live WebSocket, a
/// stop lane, or anything already in `taken`.
fn room_victim(sessions: &[Session], taken: u32) -> Option<usize> {
    let pick = |ws: bool| {
        let mut pick: Option<(usize, i64)> = None;
        for (i, s) in sessions.iter().enumerate().take(32) {
            if taken & (1 << i) != 0 || s.stop_lane || s.websocket != ws {
                continue;
            }
            let age = if ws { s.unheard_us } else { s.idle_us };
            let floor = if ws { WS_UNANSWERED_US } else { FULL_EVICT_IDLE_US };
            if age < floor {
                continue;
            }
            if pick.is_none_or(|(_, a)| age > a) {
                pick = Some((i, age));
            }
        }
        pick.map(|(i, _)| i)
    };
    pick(true).or_else(|| pick(false))
}

/// Free heap below which a NEW session (a Stop on a fresh connection) may not
/// get as far as its answer.
///
/// MEASURED, NOT DERIVED (QEMU, integration of WP-I2, 2026-11-29): with
/// 17.5 KB free a new session completed its handshake and then failed its
/// first request, `Dynamic Impl: alloc(4437 bytes) failed` /
/// `uri handler execution failed`, because the request's record buffers in and
/// out (~4.4 KB each) come on top of the handshake's key exchange. 24 KB is the
/// same figure as the BLE floor (`ble::HEAP_FLOOR_BYTES`), derived there from
/// the same parts.
pub const HANDSHAKE_RESERVE_BYTES: u32 = 24 * 1024;

/// The capacity [`reap`] should judge the table against.
///
/// HEAP, NOT THE TABLE, RUNS OUT FIRST on the no-PSRAM board: each session at
/// rest holds ~3.7 KB, and after BLE board 1 has ~30 KB, so a handshake stops
/// fitting at five or six sessions while the table has room for
/// `table`. A table with room but no heap admits nothing (the new session's
/// handshake fails to allocate), and the full-table eviction that keeps a slot
/// for Stop would never fire. So with less than [`HANDSHAKE_RESERVE_BYTES`]
/// free (or no block of [`LARGEST_BLOCK_MIN_BYTES`]) the table is treated as
/// FULL at what is open now, and `reap` sheds one
/// idle REST lane per tick, never a WebSocket, until a handshake fits.
/// The largest free block below which a TLS record buffer may not be found
/// even with [`HANDSHAKE_RESERVE_BYTES`] free in total: one input and one
/// output record buffer (4,437 B each, `CONFIG_MBEDTLS_DYNAMIC_BUFFER`) must
/// each be ONE allocation, and the key exchange wants more.
pub const LARGEST_BLOCK_MIN_BYTES: u32 = 8 * 1024;

/// How the heap stands for a NEW TLS session (bd 2ge4), checked BEFORE it
/// allocates anything (`net::http::open_impl`).
///
/// Before this check a handshake started on whatever was left: on board 1
/// (soak 0532) a router mDNS storm pinning ~25 KB of Wi-Fi buffers plus a
/// handshake took the heap to 348 B, and the failure landed on whichever
/// allocation came next, Wi-Fi's or another session's. A FLOOR, NOT A
/// GUARANTEE: Wi-Fi, lwIP and mDNS allocate on their own tasks after it.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum HandshakeHeap {
    /// [`HANDSHAKE_RESERVE_BYTES`] free and a [`LARGEST_BLOCK_MIN_BYTES`]
    /// block: admit as it comes.
    Comfortable,
    /// Short of the reserve, above the floor: shed idle sessions until the
    /// reserve (bd t18x), then admit whatever that bought. NEVER refused: the
    /// old firmware answered a Stop here (QEMU, 21.8 KB free), and refusing a
    /// Stop that would have landed is the worse failure.
    Tight,
    /// Below [`HANDSHAKE_FLOOR_BYTES`], or no [`FLOOR_BLOCK_BYTES`] block: the
    /// handshake and its first request cannot fit. Shed one session, look
    /// again, and refuse the connection if still short.
    Short,
}

/// The least free heap a new session is started on, MEASURED in QEMU
/// (sockbudget, b4daa90 / ead4d92): a new session at ~12 KB internal free
/// (13,976 B by `esp_get_free_heap_size`) failed its first request
/// mid-body, while one at 15,708 B answered its Stop. A handshake and first
/// request draw ~12 KB (rjlb: 37,048 -> 25,112 B). 14 KB sits above the
/// failure with ~1.5 KB to spare; the reaper's [`HANDSHAKE_RESERVE_BYTES`] is
/// the comfortable figure it sheds toward.
pub const HANDSHAKE_FLOOR_BYTES: u32 = 14 * 1024;

/// The smallest largest-block a new session is started on: its largest single
/// allocation is the 2,389 B OUT record buffer (OUT 2048 + 341) or a small
/// request's IN record.
pub const FLOOR_BLOCK_BYTES: u32 = 4 * 1024;

pub fn admit_handshake(free_heap: u32, largest_block: u32) -> HandshakeHeap {
    if free_heap >= HANDSHAKE_RESERVE_BYTES && largest_block >= LARGEST_BLOCK_MIN_BYTES {
        HandshakeHeap::Comfortable
    } else if free_heap >= HANDSHAKE_FLOOR_BYTES && largest_block >= FLOOR_BLOCK_BYTES {
        HandshakeHeap::Tight
    } else {
        HandshakeHeap::Short
    }
}

/// The most frame bytes a `/ws` push packs into one TLS record (bd wxcs).
pub const WS_RECORD_MAX: usize = 2048;

/// What ONE mbedtls write allocates, whole, whatever the record's size: the
/// OUT buffer under CONFIG_MBEDTLS_DYNAMIC_BUFFER, content 2048 + 341 B
/// (sdkconfig.defaults, "OUT 4096 -> 2048"; board 1 and QEMU log it as
/// "alloc(2389 bytes) failed").
pub const TLS_WRITE_BUFFER_BYTES: u32 = 2389;

/// Slack over [`TLS_WRITE_BUFFER_BYTES`] for the allocator's block header and
/// whatever another task takes between the check and the write.
pub const TLS_WRITE_MARGIN_BYTES: u32 = 256;

/// Whether a TLS write can get its OUT buffer now, given the largest free
/// internal block (INTERNAL|8BIT, RTC fast RAM included: with software AES
/// the buffer may live there, dn53).
///
/// A write whose buffer allocation fails fails the send and dooms the session;
/// a `/ws` push that would hit that holds the record back instead (the socket
/// backs off a tick, `WsLiveness::pushed`) and the socket lives. QEMU
/// sockbudget A3 held the heap at ~14 KB "free" with its largest block 2-3 KB.
pub fn tls_write_fits(largest_block: u32) -> bool {
    largest_block >= TLS_WRITE_BUFFER_BYTES + TLS_WRITE_MARGIN_BYTES
}

/// The session a NEW handshake that is not [`HandshakeHeap::Comfortable`] may close
/// first, freeing its TLS state at once: a doomed session (it can only fail),
/// else the longest-idle REST lane idle at least [`FULL_EVICT_IDLE_US`]. Never
/// a WebSocket, a session busy or mid-burst, or a stop lane. `taken` marks
/// sessions already shed, so a caller short of the floor sheds lane after
/// lane (one freed TLS context is ~1.7-3.3 KB) and refuses only when none is
/// left and it is still [`HandshakeHeap::Short`].
pub fn shed_for_handshake(sessions: &[Session], taken: u32) -> Option<usize> {
    sessions
        .iter()
        .enumerate()
        .take(32)
        .position(|(i, s)| s.doomed && taken & (1 << i) == 0)
        .or_else(|| room_victim(sessions, taken))
}

pub fn reap_capacity(table: usize, open: usize, free_heap: u32, largest_block: u32) -> usize {
    if admit_handshake(free_heap, largest_block) != HandshakeHeap::Comfortable {
        open.min(table)
    } else {
        table
    }
}

/// What the handshake in progress waited on, for its slow-handshake line, and
/// the lowest free heap seen while it ran, for its refusal line (bd 2ge4).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct HsWaits {
    w: [(u16, u8, bool); HS_WAITS_KEPT],
    n: u8,
    min_free: u32,
}

/// Long waits a handshake keeps.
pub const HS_WAITS_KEPT: usize = 4;

/// The longest [`HsWaits::write_text`] can write.
pub const HS_WAITS_TEXT_MAX: usize = 128;

impl HsWaits {
    pub const fn new() -> HsWaits {
        HsWaits { w: [(0, 0, false); HS_WAITS_KEPT], n: 0, min_free: u32::MAX }
    }

    /// One long wait: how long, in which mbedtls state, and which way. The
    /// first [`HS_WAITS_KEPT`] are kept; a wait past 65 s reads as 65535 ms
    /// (the handshake's budget is seconds).
    pub fn note_wait(&mut self, ms: u32, state: u8, recv: bool) {
        let n = self.n as usize;
        if n < HS_WAITS_KEPT {
            self.w[n] = (ms.min(u16::MAX as u32) as u16, state, recv);
            self.n += 1;
        }
    }

    /// The free heap at one moment of the handshake.
    pub fn note_free(&mut self, free: u32) {
        self.min_free = self.min_free.min(free);
    }

    /// The lowest free heap noted, if any was.
    pub fn lowest_free(&self) -> Option<u32> {
        (self.min_free != u32::MAX).then_some(self.min_free)
    }

    /// "1490 ms read in state 10, ..." or "none over 100 ms". At most
    /// [`HS_WAITS_TEXT_MAX`] bytes, so the caller writes it into a fixed
    /// buffer: this runs on a slow handshake, which on board 1 is the moment
    /// the heap is lowest, and a failed Rust allocation aborts.
    pub fn write_text(&self, out: &mut impl core::fmt::Write) -> core::fmt::Result {
        if self.n == 0 {
            return out.write_str("none over 100 ms");
        }
        for (k, (ms, state, recv)) in self.w.iter().take(self.n as usize).enumerate() {
            if k > 0 {
                out.write_str(", ")?;
            }
            write!(out, "{} ms {} in state {}", ms, if *recv { "read" } else { "write" }, state)?;
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {

    // --- the handshake's silence (bd 5mue) --------------------------------

    #[test]
    fn a_handshake_waits_out_a_late_client_flight_up_to_its_budget() {
        // A live client 1.5 s late with its second flight: the handshake's
        // wait reaches it instead of calling the client silent at 1 s.
        let deadline = HANDSHAKE_BUDGET_US;
        assert_eq!(wait_ms_within(0, deadline, HANDSHAKE_SILENCE_US), Some(3000));
        assert_eq!(wait_ms_within(1_500_000, deadline, HANDSHAKE_SILENCE_US), Some(1500));
        // Still bounded: nothing past the handshake's own budget.
        assert_eq!(wait_ms_within(deadline, deadline, HANDSHAKE_SILENCE_US), None);
        // Every other phase keeps the 1 s silence.
        assert_eq!(wait_ms(0, PHASE_BUDGET_US), Some(1000));
    }

    // --- the handshake's clock: our work is not the peer's time (bd 5mue) ---

    #[test]
    fn a_handshake_with_no_work_of_ours_has_the_plain_budget() {
        let mut c = HandshakeClock::start(S);
        for k in 0..100 {
            let t = S + k * 100 * MS; // long waits, all inside the calls: the peer's
            assert_eq!(c.enter(t, HsWork::None), S + HANDSHAKE_BUDGET_US);
            c.exit(t + 100 * MS);
        }
        assert_eq!(c.credited(), 0);
    }

    #[test]
    fn our_ecc_moves_the_deadline_out_by_its_length() {
        let mut c = HandshakeClock::start(0);
        c.enter(1 * MS, HsWork::None);
        c.exit(2 * MS); // ... the Certificate flushed
        // 700 ms of key and signature before the ServerKeyExchange write
        assert_eq!(c.enter(702 * MS, HsWork::ServerKeyExchange), HANDSHAKE_BUDGET_US + 700 * MS);
        c.exit(703 * MS);
        // the client is then 2.5 s late: a wait INSIDE the read (the
        // callbacks do the waiting), inside the peer's 3 s, so served
        assert!(703 * MS < c.enter(703 * MS, HsWork::None));
        let back = 703 * MS + 2_500 * MS;
        assert!(back < c.deadline());
        c.exit(back);
        // 300 ms of shared secret before the read after ClientKeyExchange
        let d = c.enter(back + 300 * MS, HsWork::ClientKeyExchange);
        assert_eq!(d, HANDSHAKE_BUDGET_US + 1_000 * MS);
    }

    #[test]
    fn all_of_our_own_work_between_transport_calls_is_credited_not_just_the_ecc() {
        // Owner decision 2026-11-30 (dn53 follow-up): with software AES the
        // QEMU 5mue scenario logged "1275 ms our own work, 750 ms of it
        // credited" and refused a live client at 3780 ms: our record
        // encryption, DRBG and parsing between the ECC steps were charged
        // to the peer. Every gap between our transport calls is our CPU (the
        // callbacks do all the waiting), so all of it is credited.
        let mut c = HandshakeClock::start(0);
        c.enter(0, HsWork::None);
        c.exit(MS); // ClientHello read
        c.enter(MS + 300 * MS, HsWork::None); // parse it, write ServerHello: ours
        c.exit(302 * MS);
        c.enter(302 * MS + 700 * MS, HsWork::ServerKeyExchange); // ECC: ours
        c.exit(1_003 * MS);
        c.enter(1_003 * MS + 200 * MS, HsWork::None); // AES of Finished: ours
        assert_eq!(c.credited(), 1_200 * MS);
        assert_eq!(c.deadline(), HANDSHAKE_BUDGET_US + 1_200 * MS);
    }

    #[test]
    fn a_gap_before_the_first_call_is_never_credited() {
        let mut c = HandshakeClock::start(0);
        assert_eq!(c.enter(500 * MS, HsWork::ServerKeyExchange), HANDSHAKE_BUDGET_US);
        assert_eq!(c.credited(), 0);
    }

    #[test]
    fn the_credit_is_capped_in_total() {
        let mut c = HandshakeClock::start(0);
        let mut t = 0;
        for _ in 0..20 {
            for w in [HsWork::ServerKeyExchange, HsWork::ClientKeyExchange, HsWork::None] {
                c.exit(t);
                t += 5 * S; // as if the peer picked the dearest curve
                c.enter(t, w);
            }
        }
        assert_eq!(c.credited(), WORK_CREDIT_MAX_US);
        assert_eq!(c.deadline(), HANDSHAKE_BUDGET_US + WORK_CREDIT_MAX_US);
    }

    #[test]
    fn a_peer_never_gets_more_than_its_budget_of_its_own_time() {
        // A flooder: back-to-back records, each making us work as long as it
        // takes the peer to send the next (50 us in the call, 50 us ours).
        // The peer's own time stops at its budget unless our work fills the
        // cap first, and the worker is never held past budget + cap.
        let mut c = HandshakeClock::start(0);
        let mut t = 0;
        let mut peer = 0;
        while t < c.enter(t, HsWork::None) {
            c.exit(t + 50);
            peer += 50;
            t += 100;
        }
        assert!(peer <= HANDSHAKE_BUDGET_US);
        assert!(t <= HANDSHAKE_BUDGET_US + WORK_CREDIT_MAX_US);
        assert_eq!(c.credited(), WORK_CREDIT_MAX_US);
        // A quiet peer: a wait INSIDE a call is never a gap, so never ours.
        let mut q = HandshakeClock::start(0);
        q.enter(0, HsWork::None);
        q.exit(2_900 * MS);
        assert_eq!(q.enter(2_900 * MS + 1, HsWork::ServerKeyExchange), HANDSHAKE_BUDGET_US + 1);
    }

    #[test]
    fn a_handshake_peer_that_never_spoke_gets_one_silence_and_one_that_did_the_budget() {
        assert_eq!(handshake_silence_us(false), SILENCE_US);
        assert_eq!(handshake_silence_us(true), HANDSHAKE_SILENCE_US);
        // A ClientHello whose second segment is 1.3 s late is waited for.
        let deadline = HANDSHAKE_BUDGET_US;
        assert_eq!(wait_ms_within(100_000, deadline, handshake_silence_us(true)), Some(2_900));
        assert_eq!(wait_ms_within(100_000, deadline, handshake_silence_us(false)), Some(1_000));
        assert!(handshake_silence_us(true) <= HANDSHAKE_BUDGET_US);
    }

    extern crate std;
    use super::*;

    const S: i64 = 1_000_000;
    const MS: i64 = 1_000;

    fn ws(idle_us: i64) -> Session {
        Session { websocket: true, idle_us, doomed: false, stop_lane: false, unheard_us: 0 }
    }
    fn mute_ws(unheard_us: i64) -> Session {
        Session { websocket: true, idle_us: unheard_us, doomed: false, stop_lane: false, unheard_us }
    }
    fn rest(idle_us: i64) -> Session {
        Session { websocket: false, idle_us, doomed: false, stop_lane: false, unheard_us: 0 }
    }
    fn stop_lane(idle_us: i64) -> Session {
        Session { websocket: false, idle_us, doomed: false, stop_lane: true, unheard_us: 0 }
    }

    // --- WebSocket liveness --------------------------------------------

    #[test]
    fn a_session_is_not_a_live_websocket_until_its_handshake() {
        let mut l = WsLiveness::new();
        assert!(!l.live(0));
        l.heard(5 * S); // bytes on a plain HTTP session
        assert!(!l.live(5 * S));
        l.opened(10 * S);
        assert!(l.live(10 * S));
    }

    #[test]
    fn an_unheard_websocket_expires_after_the_window_even_with_no_ping() {
        let mut l = WsLiveness::new();
        l.opened(10 * S);
        assert!(l.live(10 * S + WS_HEARD_US));
        assert!(!l.live(10 * S + WS_HEARD_US + 1));
    }

    #[test]
    fn hearing_the_peer_extends_it() {
        let mut l = WsLiveness::new();
        l.opened(10 * S);
        l.heard(12 * S);
        assert!(l.live(12 * S + WS_HEARD_US));
        assert!(!l.live(12 * S + WS_HEARD_US + 1));
    }

    #[test]
    fn a_websocket_whose_send_buffer_is_full_is_skipped_until_the_window_then_gone() {
        // bd wxcs: board 1 closed a healthy app /ws whenever one push could not
        // progress for 1 s (delayed ACKs on a modem-sleeping link), and the
        // app's walk lapsed 3 s later. A full send buffer is now skipped, and
        // only a socket that has taken nothing for WS_STUCK_US is gone.
        let mut l = WsLiveness::new();
        l.opened(10 * S);
        assert_eq!(l.push_plan(11 * S, false, true), PushPlan::Skip);
        assert_eq!(l.push_plan(11 * S + WS_STUCK_US, false, true), PushPlan::Skip);
        assert_eq!(l.push_plan(11 * S + WS_STUCK_US + MS, false, true), PushPlan::Gone);
    }

    #[test]
    fn room_in_the_socket_resets_the_stuck_clock() {
        let mut l = WsLiveness::new();
        l.opened(10 * S);
        assert_eq!(l.push_plan(11 * S, false, true), PushPlan::Skip);
        assert_eq!(l.push_plan(12 * S, true, true), PushPlan::Send);
        assert_eq!(l.push_plan(12 * S + WS_STUCK_US, false, true), PushPlan::Skip);
        assert_eq!(l.push_plan(12 * S + 2 * WS_STUCK_US, false, true), PushPlan::Skip);
        assert_eq!(l.push_plan(12 * S + 2 * WS_STUCK_US + MS, false, true), PushPlan::Gone);
    }

    #[test]
    fn a_ws_record_is_held_back_when_no_block_can_take_the_writes_out_buffer() {
        // Every mbedtls write allocates the whole 2389 B OUT buffer, so the
        // record's own size does not matter; the largest block does.
        assert!(!tls_write_fits(2_176));
        assert!(!tls_write_fits(TLS_WRITE_BUFFER_BYTES));
        assert!(!tls_write_fits(TLS_WRITE_BUFFER_BYTES + TLS_WRITE_MARGIN_BYTES - 1));
        assert!(tls_write_fits(TLS_WRITE_BUFFER_BYTES + TLS_WRITE_MARGIN_BYTES));
        assert!(tls_write_fits(31 * 1024));
    }

    #[test]
    fn every_writable_ws_is_pinged_even_over_data_budget_or_backing_off() {
        // bd cuc5: every writable /ws gets a PING-only record on every push,
        // even when an earlier slow socket spent the 500 ms data budget or
        // this socket is backing off after a slow push. An unwritable socket
        // is still skipped (never waited on) and reaped past WS_STUCK_US.
        let mut l = WsLiveness::new();
        l.opened(10 * S);
        // Over data budget while writable -> PingOnly (never Skip).
        assert_eq!(l.push_plan(11 * S, true, false), PushPlan::PingOnly);
        // Backed off while writable -> PingOnly, and backoff stays intact until expiry.
        l.pushed(11 * S + 700 * MS, true);
        assert_eq!(l.push_plan(12 * S, true, true), PushPlan::PingOnly);
        assert_eq!(l.push_plan(12 * S, true, false), PushPlan::PingOnly);
        assert_eq!(l.push_plan(11 * S + 700 * MS + WS_BACKOFF_US, true, false), PushPlan::PingOnly);
        assert_eq!(l.push_plan(11 * S + 700 * MS + WS_BACKOFF_US, true, true), PushPlan::Send);
        // Unwritable while over data budget -> Skip (no wait), stuck clock advances to Gone.
        assert_eq!(l.push_plan(20 * S, false, false), PushPlan::Skip);
        assert_eq!(l.push_plan(20 * S + WS_STUCK_US, false, false), PushPlan::Skip);
        assert_eq!(l.push_plan(20 * S + WS_STUCK_US + MS, false, false), PushPlan::Gone);
        // Becoming writable again even over data budget resets stuck and sends PingOnly.
        let mut l2 = WsLiveness::new();
        l2.opened(10 * S);
        assert_eq!(l2.push_plan(11 * S, false, false), PushPlan::Skip);
        assert!(l2.is_stuck());
        assert_eq!(l2.push_plan(12 * S, true, false), PushPlan::PingOnly);
        assert!(!l2.is_stuck());
    }

    #[test]
    fn a_mute_ws_is_reaped_and_shed_by_clean_time_since_heard() {
        // bd cuc5: with every writable /ws PINGed on every push, silence is
        // pure time-since-heard (`unheard`), with no 2-PING counter that two
        // PINGs within one RTT could trip early or starvation could delay past
        // the 11 s / 15 s rules.
        assert_eq!(core::mem::size_of::<WsLiveness>(), 20);
        let mut l = WsLiveness::new();
        l.opened(10 * S);
        let at_shed = l.unheard(10 * S + WS_UNANSWERED_US).unwrap();
        assert_eq!(at_shed, WS_UNANSWERED_US);
        assert_eq!(shed_for_handshake(&[mute_ws(at_shed)], 0), Some(0));
        let at_reap = l.unheard(10 * S + WS_UNHEARD_REAP_US).unwrap();
        assert_eq!(at_reap, WS_UNHEARD_REAP_US);
        assert_eq!(reap(&[mute_ws(at_reap)], 8), 0b1);
        // Hearing a PONG resets unheard immediately; closed returns None.
        l.heard(25 * S);
        assert_eq!(l.unheard(26 * S), Some(S));
        l.closed();
        assert_eq!(l.unheard(60 * S), None);
        assert!(!l.is_open());
    }

    #[test]
    fn a_silent_app_keeps_its_run_for_the_silence_window_at_every_tick_phase() {
        // Owner decision 2026-11-30: ~10 s of silence, not ~6-7 s. Model the
        // recorder: a renewal each APP_RENEW_PERIOD_US while live() (heard
        // within WS_HEARD_US), each restarting an APP_LEASE_US lease. The run
        // stops when the lease runs out; at every phase of the tick against
        // the last moment heard it stops in [APP_SILENCE_US, + one period].
        assert_eq!(APP_SILENCE_US, 10 * S);
        for phase_ms in (0..1000).step_by(50) {
            let heard_at = 100 * S;
            let mut l = WsLiveness::new();
            l.opened(heard_at);
            let mut lease_end = heard_at + APP_LEASE_US;
            let mut t = heard_at + phase_ms * MS;
            while t <= lease_end {
                if l.live(t) {
                    lease_end = t + APP_LEASE_US;
                }
                t += APP_RENEW_PERIOD_US;
            }
            let silent_for = lease_end - heard_at;
            assert!(
                (APP_SILENCE_US..=APP_SILENCE_US + APP_RENEW_PERIOD_US).contains(&silent_for),
                "phase {phase_ms} ms: run stopped {silent_for} us after the app was last heard"
            );
        }
        // A clean leave is not silence: closed() stops renewal at once, so the
        // run ends within one lease of the leave, as before.
        let mut l = WsLiveness::new();
        l.opened(100 * S);
        l.closed();
        assert!(!l.live(100 * S + MS));
        // ...and while the leave (or anything) waits unread behind a busy
        // worker, the window is the old one (codex): renewal stops by 3 s.
        let mut l = WsLiveness::new();
        l.opened(100 * S);
        assert!(l.live_unread(100 * S + WS_HEARD_UNREAD_US, true));
        assert!(!l.live_unread(100 * S + WS_HEARD_UNREAD_US + 1, true));
        assert!(l.live_unread(100 * S + WS_HEARD_UNREAD_US + 1, false));
        assert!(WS_HEARD_UNREAD_US < WS_HEARD_US);
        // Shedding for room or reaping waits until the lease surely ran out.
        assert!(WS_UNANSWERED_US >= WS_HEARD_US + APP_LEASE_US);
        assert!(WS_UNHEARD_REAP_US > WS_UNANSWERED_US);
    }

    #[test]
    fn a_socket_stuck_past_the_window_is_not_live_even_if_it_keeps_sending() {
        // codex (bd wxcs): a client that never reads but keeps writing stays
        // heard; renewal must end when its stall passes the window, not when a
        // later push happens to revisit and close it.
        let mut l = WsLiveness::new();
        l.opened(10 * S);
        assert_eq!(l.push_plan(11 * S, false, true), PushPlan::Skip);
        l.heard(11 * S + WS_STUCK_US + MS);
        assert!(!l.live(11 * S + WS_STUCK_US + MS));
        assert_eq!(l.push_plan(11 * S + WS_STUCK_US + MS, true, true), PushPlan::Send);
        assert!(l.live(11 * S + WS_STUCK_US + MS));
    }

    #[test]
    fn a_slow_push_backs_off_one_tick_and_never_closes() {
        // A push that went out but slowly (ACKs a second late) used to close
        // the socket. Now it backs off data for WS_BACKOFF_US while still
        // sending a PING-only record when writable (bd wxcs, cuc5).
        let mut l = WsLiveness::new();
        l.opened(10 * S);
        assert_eq!(l.push_plan(11 * S, true, true), PushPlan::Send);
        l.pushed(11 * S + 700 * MS, true);
        assert_eq!(l.push_plan(12 * S, true, true), PushPlan::PingOnly);
        assert!(l.live(12 * S));
        assert_eq!(l.push_plan(11 * S + 700 * MS + WS_BACKOFF_US, true, true), PushPlan::Send);
        l.pushed(13 * S, true);
        l.pushed(15 * S, true); // slow every time: still never Gone while writable
        assert_eq!(l.push_plan(15 * S + WS_BACKOFF_US, true, true), PushPlan::Send);
        assert_eq!(l.push_plan(15 * S + WS_BACKOFF_US, true, true), PushPlan::Send);
    }

    #[test]
    fn a_fast_push_clears_a_backoff() {
        let mut l = WsLiveness::new();
        l.opened(10 * S);
        l.pushed(11 * S, true);
        l.pushed(11 * S, false);
        assert_eq!(l.push_plan(11 * S + MS, true, true), PushPlan::Send);
    }

    #[test]
    fn a_one_shot_event_waits_for_the_client_that_missed_it() {
        // codex P2 (bd wxcs): a coach turn pushed on a tick that skipped the
        // only client was lost for good. Each client now records the newest
        // event of each kind it was actually sent.
        let mut l = WsLiveness::new();
        l.opened(10 * S);
        l.start_events([4, 9]);
        assert!(!l.wants(EVENT_COACH, 4), "joined after turn 4 was delivered");
        assert!(l.wants(EVENT_COACH, 5));
        assert!(!l.wants(EVENT_COACH, 0), "0 is no event");
        l.delivered(EVENT_COACH, 5);
        assert!(!l.wants(EVENT_COACH, 5));
        assert!(l.wants(EVENT_PROFILE, 10));
        assert!(!l.wants(EVENT_PROFILE, 9));
    }

    #[test]
    fn a_websocket_silent_for_weeks_is_not_live_again() {
        // codex (bd wxcs): a u32-millisecond `heard` aliased after 2^31 ms
        // (24.9 days) and read a long-silent socket as freshly heard.
        let mut l = WsLiveness::new();
        l.opened(10 * S);
        for days in [24_i64, 25, 26, 49, 50, 75] {
            assert!(!l.live(10 * S + days * 86_400 * S), "live again after {days} days");
        }
    }

    #[test]
    fn stamps_survive_the_u32_millisecond_wrap() {
        let mut l = WsLiveness::new();
        let wrap = (u32::MAX as i64) * MS;
        l.opened(wrap - S);
        assert!(l.live(wrap + S));
        assert!(!l.live(wrap - S + WS_HEARD_US + MS));
    }

    #[test]
    fn a_closed_websocket_is_dead_at_once_and_bytes_do_not_revive_it() {
        let mut l = WsLiveness::new();
        l.opened(10 * S);
        l.closed();
        assert!(!l.live(10 * S));
        l.heard(10 * S);
        assert!(!l.live(10 * S));
    }

    // --- phases --------------------------------------------------------

    #[test]
    fn a_dribbler_is_bounded_by_the_phase_not_by_each_recv() {
        // One byte every 0.9 s: every call returns inside SILENCE, and the
        // calls are back to back. The old per-recv rule never fired.
        let mut c = IoClock::opened(0);
        let t0 = 10 * S;
        let deadline = c.enter(t0, Io::Recv).unwrap();
        assert_eq!(deadline, t0 + PHASE_BUDGET_US);
        c.exit(t0);
        let mut now = t0;
        let mut calls = 0;
        // the parser asks again at once each time: same phase, until it ends
        while let Some(d) = c.enter(now, Io::Recv) {
            assert_eq!(d, deadline);
            let Some(ms) = wait_ms(now, d) else { break };
            assert!(ms as i64 * MS <= SILENCE_US);
            now += 900 * MS; // the byte arrives
            c.exit(now);
            calls += 1;
            assert!(calls < 100, "the phase never ended");
        }
        assert!(c.doomed());
        assert!(now >= deadline && now < deadline + SILENCE_US);
    }

    #[test]
    fn our_own_gap_starts_a_new_phase() {
        let mut c = IoClock::opened(0);
        let d1 = c.enter(S, Io::Recv).unwrap();
        c.exit(S + 5 * MS);
        // a request, then the return to select, then the next request
        let t2 = S + 5 * MS + PHASE_GAP_US;
        let d2 = c.enter(t2, Io::Recv).unwrap();
        assert_eq!(d2, t2 + PHASE_BUDGET_US);
        assert!(d2 > d1);
    }

    #[test]
    fn a_short_gap_stays_in_the_phase() {
        let mut c = IoClock::opened(0);
        let d1 = c.enter(S, Io::Recv).unwrap();
        c.exit(S + MS);
        assert_eq!(c.enter(S + MS + PHASE_GAP_US - 1, Io::Recv), Some(d1));
    }

    #[test]
    fn back_to_back_requests_each_get_their_own_phase() {
        // A client fetching three lists in a row on one keep-alive session,
        // each answered in 1.2 s over slow Wi-Fi, with ~20 ms between a
        // response and the next request. No gap reaches PHASE_GAP_US, but each
        // request must still get its own budget: 3.6 s chained into one phase
        // would doom a healthy client on its third list.
        let mut c = IoClock::opened(0);
        let mut t = S;
        for _ in 0..3 {
            let d = c.enter(t, Io::Recv).unwrap(); // the request
            assert_eq!(d, t + PHASE_BUDGET_US, "a new request opens a phase");
            c.exit(t + MS);
            t += MS;
            // the response streams out in chunks, in the request's phase
            for _ in 0..12 {
                assert_eq!(c.enter(t, Io::Send), Some(d));
                t += 100 * MS;
                c.exit(t);
            }
            t += 20 * MS;
        }
    }

    #[test]
    fn a_slow_reader_stays_in_one_phase() {
        // M7: back-to-back chunk sends to a peer that drains slowly.
        let mut c = IoClock::opened(0);
        let d = c.enter(S, Io::Recv).unwrap();
        c.exit(S);
        let mut t = S;
        while let Some(got) = c.enter(t, Io::Send) {
            assert_eq!(got, d);
            match wait_ms(t, d) {
                Some(_) => {}
                None => break,
            }
            t += 900 * MS;
            c.exit(t);
        }
        assert!(t >= d && t < d + SILENCE_US, "{t} vs {d}");
    }

    #[test]
    fn a_purge_after_the_response_gets_one_bounded_phase() {
        // L9b: a handler answers without reading its body, then IDF purges the
        // declared length. The purge is a recv after a send: its own phase,
        // which then bounds it like any other.
        let mut c = IoClock::opened(0);
        let d1 = c.enter(S, Io::Recv).unwrap();
        c.exit(S + MS);
        assert_eq!(c.enter(S + 2 * MS, Io::Send), Some(d1));
        c.exit(S + 3 * MS);
        let d2 = c.enter(S + 4 * MS, Io::Recv).unwrap();
        assert_eq!(d2, S + 4 * MS + PHASE_BUDGET_US);
    }

    #[test]
    fn the_first_call_after_the_handshake_starts_its_own_phase() {
        // The handshake had its own budget. The first request must not inherit
        // what is left of it, or a slow-but-healthy handshake would shorten
        // the request after it.
        let mut c = IoClock::opened(5 * S);
        assert_eq!(c.enter(5 * S + MS, Io::Recv), Some(5 * S + MS + PHASE_BUDGET_US));
    }

    #[test]
    fn a_doomed_session_fails_every_later_call_even_after_a_gap() {
        // A gap opened by OUR processing (a chunked response rendering the
        // next record) must not hand a slow reader a fresh budget.
        let mut c = IoClock::opened(0);
        let d = c.enter(S, Io::Recv).unwrap();
        assert_eq!(on_timeout(d, d), Timeout::Expired);
        c.doom();
        assert!(c.doomed());
        assert_eq!(c.enter(d + 10 * S, Io::Recv), None);
        assert_eq!(c.enter(d + 100 * S, Io::Recv), None);
    }

    #[test]
    fn a_call_that_starts_past_its_deadline_dooms_without_waiting() {
        // A peer that keeps data flowing so no call ever has to wait is still
        // held to the budget, at the next call boundary.
        let mut c = IoClock::opened(0);
        let d = c.enter(S, Io::Recv).unwrap();
        c.exit(d - 1);
        assert_eq!(c.enter(d, Io::Recv), None);
        assert!(c.doomed());
    }

    #[test]
    fn a_wait_is_one_silence_at_most_and_never_past_the_deadline() {
        assert_eq!(wait_ms(0, 3 * S), Some(1_000));
        assert_eq!(wait_ms(0, 400 * MS), Some(400));
        // rounded UP, so a wait can never end before the deadline and spin
        assert_eq!(wait_ms(0, 1), Some(1));
        assert_eq!(wait_ms(0, 1_500), Some(2));
        assert_eq!(wait_ms(3 * S, 3 * S), None);
        assert_eq!(wait_ms(4 * S, 3 * S), None);
    }

    #[test]
    fn a_quiet_peer_is_silence_and_an_overrun_is_expiry() {
        assert_eq!(on_timeout(S, 3 * S), Timeout::Silence);
        assert_eq!(on_timeout(3 * S, 3 * S), Timeout::Expired);
        assert_eq!(on_timeout(4 * S, 3 * S), Timeout::Expired);
    }

    #[test]
    fn idle_is_measured_from_the_last_call_that_returned() {
        let mut c = IoClock::opened(2 * S);
        assert_eq!(c.idle(7 * S), 5 * S);
        c.enter(8 * S, Io::Recv);
        c.exit(9 * S);
        assert_eq!(c.idle(12 * S), 3 * S);
    }

    #[test]
    fn the_budgets_keep_their_order() {
        // The body deadline (2.5 s, net::api) must fire before the phase does,
        // so a dribbled body still gets its 408.
        assert!(PHASE_BUDGET_US > 2_500_000);
        // A healthy keep-alive gap between two requests must start a new phase.
        assert!(PHASE_GAP_US < FULL_EVICT_IDLE_US);
        // One silence fits inside a phase.
        assert!(SILENCE_US < PHASE_BUDGET_US);
        assert!(FULL_EVICT_IDLE_US < IDLE_REAP_US);
    }

    // --- reaping -------------------------------------------------------

    #[test]
    fn four_idle_keepalive_sessions_free_one_slot_for_stop() {
        // H6, four quiet sessions: four handshakes plus a GET each, then silence.
        let t = [rest(5 * S), rest(4 * S), rest(3 * S), rest(2 * S)];
        assert_eq!(reap(&t, 4), 0b0001);
    }

    #[test]
    fn the_websocket_is_never_chosen_even_when_it_is_the_oldest() {
        // H6, the benign form: the app's /ws plus three stale pooled lanes.
        let t = [ws(60 * S), rest(3 * S), rest(4 * S), rest(2 * S)];
        assert_eq!(reap(&t, 4), 0b0100);
        let all_ws = [ws(60 * S), ws(60 * S), ws(60 * S), ws(60 * S)];
        assert_eq!(reap(&all_ws, 4), 0);
        let long_idle_ws = [ws(IDLE_REAP_US * 10)];
        assert_eq!(reap(&long_idle_ws, 4), 0);
    }

    #[test]
    fn a_table_with_room_keeps_the_apps_pooled_lanes() {
        // The app holds /ws + two idle lanes (REST_LANES = 2). One slot is
        // still free, so nothing is closed and its next Stop needs no handshake.
        let t = [ws(0), rest(20 * S), rest(10 * S)];
        assert_eq!(reap(&t, 4), 0);
    }

    #[test]
    fn a_session_mid_burst_is_not_cut() {
        let t = [rest(FULL_EVICT_IDLE_US - 1), rest(500 * MS), rest(0), ws(0)];
        assert_eq!(reap(&t, 4), 0);
    }

    #[test]
    fn a_long_idle_session_is_closed_even_with_room() {
        let t = [ws(0), rest(IDLE_REAP_US), rest(IDLE_REAP_US - 1)];
        assert_eq!(reap(&t, 4), 0b010);
    }

    #[test]
    fn a_doomed_session_is_closed_and_a_doomed_websocket_too() {
        let mut d = rest(0);
        d.doomed = true;
        let mut dw = ws(0);
        dw.doomed = true;
        assert_eq!(reap(&[rest(0), d, dw], 4), 0b110);
    }

    #[test]
    fn closing_for_age_already_makes_room() {
        // One session is past IDLE_REAP: that frees the slot, so no second
        // session is evicted on top of it.
        let t = [rest(IDLE_REAP_US), rest(5 * S), rest(4 * S), ws(0)];
        assert_eq!(reap(&t, 4), 0b0001);
    }

    #[test]
    fn a_full_table_of_fresh_sessions_closes_nothing() {
        let t = [rest(0), rest(10 * MS), ws(0), rest(999 * MS)];
        assert_eq!(reap(&t, 4), 0);
    }

    #[test]
    fn an_empty_or_overfull_table_is_handled() {
        assert_eq!(reap(&[], 4), 0);
        // More sessions than capacity can only happen if the two numbers ever
        // drift apart; the reaper still frees one slot rather than panic.
        let t = [rest(2 * S), rest(3 * S), rest(4 * S), rest(5 * S), rest(6 * S)];
        assert_eq!(reap(&t, 4), 0b10000);
    }

    // --- heap as capacity ---------------------------------------------------

    #[test]
    fn with_heap_to_spare_the_table_is_the_capacity() {
        assert_eq!(reap_capacity(8, 6, HANDSHAKE_RESERVE_BYTES, 64 * 1024), 8);
        assert_eq!(reap_capacity(8, 6, 40 * 1024, 64 * 1024), 8);
    }

    #[test]
    fn short_of_a_handshake_the_open_sessions_are_the_capacity() {
        assert_eq!(reap_capacity(8, 6, HANDSHAKE_RESERVE_BYTES - 1, 64 * 1024), 6);
        assert_eq!(reap_capacity(8, 0, 0, 64 * 1024), 0);
        // Never above the table, whatever is reported open.
        assert_eq!(reap_capacity(8, 9, 0, 64 * 1024), 8);
    }

    #[test]
    fn two_apps_short_of_heap_shed_one_idle_rest_lane_and_never_a_websocket() {
        // Two apps: a /ws and two idle REST lanes each, 10 KB free.
        let t = [ws(5 * S), rest(2 * S), rest(3 * S), ws(5 * S), rest(4 * S), rest(1500 * MS)];
        let mask = reap(&t, reap_capacity(8, t.len(), 10 * 1024, 64 * 1024));
        assert_eq!(mask, 0b10000, "the longest-idle REST lane, alone");
        // With the heap back, nothing is shed.
        assert_eq!(reap(&t, reap_capacity(8, t.len(), HANDSHAKE_RESERVE_BYTES, 64 * 1024)), 0);
    }

    #[test]
    fn a_fragmented_heap_with_no_record_sized_block_counts_as_short() {
        // 40 KB free in total, but nothing as large as one record buffer.
        assert_eq!(reap_capacity(8, 6, 40 * 1024, 4 * 1024), 6);
        assert_eq!(reap_capacity(8, 6, 40 * 1024, LARGEST_BLOCK_MIN_BYTES), 8);
    }

    #[test]
    fn short_of_heap_a_busy_lane_is_not_shed() {
        let t = [ws(5 * S), rest(10 * MS), rest(999 * MS), ws(5 * S)];
        assert_eq!(reap(&t, reap_capacity(8, t.len(), 0, 64 * 1024)), 0);
    }

    // --- heap-aware admission of a NEW handshake (bd 2ge4) -------------------

    #[test]
    fn with_its_reserve_a_handshake_is_admitted_as_it_comes() {
        assert_eq!(admit_handshake(HANDSHAKE_RESERVE_BYTES, LARGEST_BLOCK_MIN_BYTES), HandshakeHeap::Comfortable);
        assert_eq!(admit_handshake(64 * 1024, 31 * 1024), HandshakeHeap::Comfortable);
    }

    #[test]
    fn short_of_its_reserve_but_above_the_floor_a_handshake_sheds_first_and_is_never_refused() {
        // QEMU rjlb (ead4d92): a Stop at ~21.8 KB free, largest block 7.5 KB,
        // was answered by the old firmware and refused by a 24 KB floor.
        assert_eq!(admit_handshake(HANDSHAKE_RESERVE_BYTES - 1, 64 * 1024), HandshakeHeap::Tight);
        assert_eq!(admit_handshake(21_828, 7_680), HandshakeHeap::Tight);
        assert_eq!(admit_handshake(HANDSHAKE_FLOOR_BYTES, FLOOR_BLOCK_BYTES), HandshakeHeap::Tight);
        // QEMU A3 (ead4d92): two apps at 12,392 B; one lane shed gave 15,708 B
        // (largest 7,680 B), and the old firmware answered that Stop.
        assert_eq!(admit_handshake(15_708, 7_680), HandshakeHeap::Tight);
    }

    #[test]
    fn below_the_floor_a_handshake_is_short() {
        // Board 1, soak 0532: the storm and a handshake left 348 B.
        assert_eq!(admit_handshake(348, 348), HandshakeHeap::Short);
        assert_eq!(admit_handshake(HANDSHAKE_FLOOR_BYTES - 1, 64 * 1024), HandshakeHeap::Short);
        // Enough in total, nothing as large as one record buffer.
        assert_eq!(admit_handshake(40 * 1024, FLOOR_BLOCK_BYTES - 1), HandshakeHeap::Short);
    }

    #[test]
    fn the_floor_is_below_the_reserve_and_above_a_handshakes_draw() {
        assert!(HANDSHAKE_FLOOR_BYTES < HANDSHAKE_RESERVE_BYTES);
        assert!(FLOOR_BLOCK_BYTES < LARGEST_BLOCK_MIN_BYTES);
        // QEMU rjlb (ead4d92): a new session's handshake and first request drew
        // 37,048 -> 25,112 B; the OUT record buffer is 2,048 + 341 B.
        assert!(HANDSHAKE_FLOOR_BYTES >= 37_048 - 25_112);
        assert!(FLOOR_BLOCK_BYTES >= 2_048 + 341);
    }

    #[test]
    fn the_reaper_sheds_exactly_where_admission_stops_being_comfortable() {
        for (free, largest) in [(0, 0), (HANDSHAKE_RESERVE_BYTES - 1, 64 * 1024), (HANDSHAKE_RESERVE_BYTES, 64 * 1024), (40 * 1024, 4 * 1024)] {
            assert_eq!(
                reap_capacity(8, 5, free, largest) == 8,
                admit_handshake(free, largest) == HandshakeHeap::Comfortable,
                "{free} {largest}"
            );
        }
    }

    #[test]
    fn short_of_heap_a_new_handshake_sheds_the_room_victim() {
        let t = [ws(9 * S), rest(2 * S), rest(5 * S), rest(1500 * MS)];
        assert_eq!(shed_for_handshake(&t, 0), Some(2));
    }

    #[test]
    fn a_doomed_session_is_shed_first_websocket_or_not() {
        let mut dw = ws(0);
        dw.doomed = true;
        let t = [rest(20 * S), dw];
        assert_eq!(shed_for_handshake(&t, 0), Some(1));
    }

    #[test]
    fn a_new_handshake_never_sheds_a_websocket_a_busy_lane_or_a_stop_lane() {
        let t = [ws(60 * S), rest(FULL_EVICT_IDLE_US - 1), stop_lane(20 * S), rest(0)];
        assert_eq!(shed_for_handshake(&t, 0), None);
        assert_eq!(shed_for_handshake(&[], 0), None);
    }

    #[test]
    fn the_reaper_never_sheds_a_stop_lane_for_room() {
        // Short of heap: the stop lane is the longest idle, but a REST lane goes.
        let t = [ws(5 * S), stop_lane(20 * S), rest(2 * S)];
        assert_eq!(reap(&t, reap_capacity(8, t.len(), 0, 64 * 1024)), 0b100);
        // Only a stop lane idle: nothing is shed for room.
        let t = [ws(5 * S), stop_lane(20 * S)];
        assert_eq!(reap(&t, reap_capacity(8, t.len(), 0, 64 * 1024)), 0);
        // A full table likewise.
        let t = [stop_lane(9 * S), rest(5 * S), ws(0), rest(0)];
        assert_eq!(reap(&t, 4), 0b0010);
    }

    #[test]
    fn a_stop_lane_is_still_closed_for_age_or_doom() {
        let mut d = stop_lane(0);
        d.doomed = true;
        assert_eq!(reap(&[stop_lane(IDLE_REAP_US), d], 8), 0b11);
    }

    // --- the handshake's waits and lowest heap, without the heap (bd 2ge4) ---

    fn text(w: &HsWaits) -> std::string::String {
        let mut out = std::string::String::new();
        w.write_text(&mut out).unwrap();
        out
    }

    #[test]
    fn the_waits_read_as_the_slow_handshake_line_says() {
        let mut w = HsWaits::new();
        assert_eq!(text(&w), "none over 100 ms");
        w.note_wait(1490, 10, true);
        w.note_wait(3, 7, false);
        assert_eq!(text(&w), "1490 ms read in state 10, 3 ms write in state 7");
    }

    #[test]
    fn the_worst_case_text_fits_its_fixed_buffer() {
        let mut w = HsWaits::new();
        for _ in 0..HS_WAITS_KEPT + 2 {
            w.note_wait(u32::MAX, u8::MAX, false);
        }
        let t = text(&w);
        assert_eq!(t.matches("65535 ms write in state 255").count(), HS_WAITS_KEPT, "{t}");
        assert!(t.len() <= HS_WAITS_TEXT_MAX, "{} > {}: {t}", t.len(), HS_WAITS_TEXT_MAX);
    }

    #[test]
    fn the_lowest_free_heap_is_the_minimum_noted() {
        let mut w = HsWaits::new();
        assert_eq!(w.lowest_free(), None);
        w.note_free(60_000);
        w.note_free(348);
        w.note_free(41_000);
        assert_eq!(w.lowest_free(), Some(348));
        assert_eq!(HsWaits::new(), HsWaits { min_free: u32::MAX, ..HsWaits::new() });
    }

    #[test]
    fn the_record_is_smaller_than_the_one_it_replaced() {
        // The static it lives in (net::http::HS_WAITS) was a usize and four
        // (u32, u8, bool): 36 B on the board. No RAM is added (72 B headroom).
        assert!(core::mem::size_of::<HsWaits>() <= 24);
    }

    #[test]
    fn short_of_the_floor_admission_sheds_lane_after_lane_until_none_is_left() {
        // QEMU A3 (local, 0797491): one shed freed 1.7 KB (12,372 -> 14,108 B),
        // under the floor, with three more idle REST lanes still open. Each
        // call skips what is already taken: doomed first, then longest idle.
        let mut dw = ws(0);
        dw.doomed = true;
        let t = [ws(9 * S), rest(2 * S), stop_lane(30 * S), rest(5 * S), dw, rest(3 * S), rest(500 * MS)];
        let mut taken = 0u32;
        let mut order = std::vec::Vec::new();
        while let Some(k) = shed_for_handshake(&t, taken) {
            assert_eq!(taken & (1 << k), 0, "{k} chosen twice");
            taken |= 1 << k;
            order.push(k);
        }
        assert_eq!(order, [4, 3, 5, 1], "doomed, then REST lanes by idle; never the /ws, the stop lane or a busy lane");
    }

    // --- WebSockets that stopped answering (load test, board 1) ------------

    #[test]
    fn a_websocket_reports_how_long_it_has_gone_unheard() {
        let mut l = WsLiveness::new();
        assert_eq!(l.unheard(5 * S), None);
        l.opened(10 * S);
        assert_eq!(l.unheard(10 * S), Some(0));
        l.heard(12 * S);
        assert_eq!(l.unheard(20 * S), Some(8 * S));
        l.closed();
        assert_eq!(l.unheard(30 * S), None);
    }

    #[test]
    fn a_websocket_unheard_past_the_reap_window_is_closed_even_with_room() {
        let t = [ws(60 * S), mute_ws(WS_UNHEARD_REAP_US), mute_ws(WS_UNHEARD_REAP_US - 1)];
        assert_eq!(reap(&t, 8), 0b010);
    }

    #[test]
    fn making_room_takes_the_stalest_unanswering_websocket_before_a_rest_lane() {
        // Full table: a /ws unanswered past WS_UNANSWERED_US (its lease
        // lapsed) goes before the app's idle REST lane; a live /ws never does.
        let t = [ws(60 * S), rest(20 * S), mute_ws(WS_UNANSWERED_US), mute_ws(WS_UNANSWERED_US + 3 * S)];
        assert_eq!(reap(&t, 4), 0b1000);
        // Heap short: the same order for a new handshake, then the REST lane.
        let mut taken = 0u32;
        let mut order = std::vec::Vec::new();
        while let Some(k) = shed_for_handshake(&t, taken) {
            taken |= 1 << k;
            order.push(k);
        }
        assert_eq!(order, [3, 2, 1]);
        // A /ws a skipped PING or a PONG in flight away from live: never shed.
        assert_eq!(shed_for_handshake(&[mute_ws(WS_UNANSWERED_US - 1)], 0), None);
        assert_eq!(reap(&[mute_ws(WS_UNANSWERED_US - 1), rest(0)], 2), 0);
    }
}
