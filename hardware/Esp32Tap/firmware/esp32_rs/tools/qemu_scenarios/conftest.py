"""Fixtures for the Rust-image-only QEMU scenarios.

These scenarios live OUTSIDE `firmware/esp32/tools/qemu_harness/` on purpose.
That directory is the COMMITTED gate and the mandate is that it runs against
the Rust image byte-for-byte unmodified; adding a file to it — even a purely
additive one — would make `git diff` non-empty and make the "unchanged
harness" claim unverifiable at a glance. So the committed harness is reused as
a LIBRARY (`QemuSession`, `synth`, and the scenario helpers) and the extra
coverage sits here.

The fixture is a deliberate ~20-line copy of the committed `qemu` factory
rather than a plugin import: it keeps this directory's collection independent
of the harness's own conftest, which is what lets `run_harness.sh` invoke the
committed harness in exactly its documented form and this directory
separately.
"""

from __future__ import annotations

import os
import re
import sys
import tempfile
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
ESP32_RS = HERE.parents[1]
REPO_ROOT = ESP32_RS.parents[3]
sys.path.insert(0, str(HERE.parent))
# The VERIFIED COPY of the committed harness (tools/qemu_harness/), whose ten
# files are asserted byte-identical to `git show HEAD:` on every run by
# tools/verify_harness_copy.py. Importing it from here rather than from the
# C++ tree is what lets `Path(__file__).parents[1]` inside the harness resolve
# to esp32_rs/ with NO environment variable and NO edit to a committed file.
HARNESS = ESP32_RS / "tools" / "qemu_harness"
sys.path.insert(0, str(HARNESS))

from artifact_provenance import shared_bundle  # noqa: E402
from qemu_session import _QTAUDIT_RE, QemuSession, _verify_current  # noqa: E402

ESP32_DIR = ESP32_RS
TEST_BUILD = "build_qemu_test"


@pytest.fixture(scope="session", autouse=True)
def _verified_test_bundle():
    with shared_bundle(REPO_ROOT, "qemu-test") as bundle:
        result = _verify_current(REPO_ROOT, "qemu-test", bundle)
        if not result.ok:
            pytest.fail(
                f"qemu-test artifact provenance failed: {result.message}",
                pytrace=False,
            )
        yield bundle


@pytest.fixture
def qemu(request, _verified_test_bundle):
    """Factory: boot the qemu-test image. Sessions are closed on teardown, and
    dumped first if the test failed."""
    sessions: list[QemuSession] = []

    def factory(**kwargs) -> QemuSession:
        s = QemuSession(ESP32_DIR, TEST_BUILD, **kwargs)
        sessions.append(s)
        return s

    # For pytest_runtest_makereport: a failure report is redacted with the
    # secrets these sessions registered (register_secret).
    factory.sessions = sessions
    yield factory

    failed = getattr(request.node, "rep_call", None)
    crashes: list[str] = []
    deaths: list[str] = []
    saved: list[str] = []
    for n, s in enumerate(sessions):
        try:
            if failed is not None and failed.failed:
                print(safe_dump(s))
            found = _crash_lines(s)
            crashes += found
            died = _qemu_died(s)
            if died:
                deaths.append(f"session {n}: {died}")
            if found or died:
                saved.append(_save_crash_log(request.node.nodeid, n, s, found, died))
        finally:
            app_ws = getattr(s, "_app_ws", None)
            if app_ws is not None:
                try:
                    app_ws.__exit__(None, None, None)
                except Exception:  # noqa: BLE001
                    pass
            s.close()
    # A CRASH IS NAMED, NOT INFERRED. A stack overflow in the httpd task once
    # reached a test as `RemoteDisconnected: Remote end closed connection
    # without response` — which reads like a flaky socket and is in fact the
    # device REBOOTING, which drops the relay mid-run. Every session is checked
    # for the guest's own crash banners so the failure says what happened, and
    # so a crash during a test that otherwise PASSED cannot go unnoticed.
    #
    # The same holds for the emulator itself: a QEMU that exited (or closed
    # its UART1 socket) under a session the test never closed means the last
    # stretch of the test ran against nothing, so it FAILS even with no guest
    # banner (bd precor-9_3x-l012 is one such host crash). A session the test
    # closed on purpose (QemuSession._closed) is not a death.
    if crashes or deaths:
        raise AssertionError(
            ("the guest crashed:\n  " + "\n  ".join(crashes) if crashes else "")
            + ("\n" if crashes and deaths else "")
            + (
                "the host QEMU died under the test (not closed by it):\n  " + "\n  ".join(deaths)
                if deaths
                else ""
            )
            + "".join(f"\n  full UART log: {p}" for p in saved)
        )


# Substrings the guest only ever prints when something went badly wrong. Kept
# narrow on purpose: `qemu_smoke.sh` owns the exhaustive forbidden-string list,
# and a broad match here would fire on ordinary ESP_LOGE lines (the emulated
# NIC logs a benign multicast-filter error on every boot).
_CRASH_MARKERS = (
    "A stack overflow in task",
    "Guru Meditation Error",
    "Task watchdog got triggered",
    "assert failed:",
)


def _crash_log_dir(override: str | None) -> Path:
    """Where a crashed session's UART log goes. OUTSIDE the source tree on
    purpose: the artifact provenance check snapshots the tree, so a log written
    into it would make the next run's image look stale. An override that
    resolves inside REPO_ROOT is refused, not honoured."""
    d = Path(override) if override else Path(tempfile.gettempdir()) / "esp32tap-qemu-crashes"
    resolved = d.expanduser().resolve()
    if resolved == REPO_ROOT or REPO_ROOT in resolved.parents:
        raise ValueError(
            f"ESP32TAP_CRASH_LOG_DIR={override!r} resolves to {resolved}, inside the "
            f"checkout {REPO_ROOT}; crash logs must be written outside it"
        )
    return resolved


CRASH_LOG_DIR = _crash_log_dir(os.environ.get("ESP32TAP_CRASH_LOG_DIR"))


def _qemu_died(session) -> str | None:
    """Why the emulator itself went away under the test (a host QEMU segfault
    closes its sockets, bd precor-9_3x-l012), or None. Read before close().
    A session the test closed itself is not a death."""
    if getattr(session, "_closed", False):
        return None
    proc = getattr(session, "proc", None)
    rc = proc.poll() if proc is not None else None
    reader = getattr(session, "_reader_error", None)
    if rc is None and reader is None:
        return None
    return f"qemu process rc={rc!r}; UART1 reader error={reader!r}"


def _save_crash_log(nodeid: str, n: int, session, crash_lines: list[str], died: str | None) -> str:
    """Save everything the session captured, so a crash that does not
    reproduce can still be diagnosed (PC, EXCVADDR, backtrace, what ran
    before). Never raises: losing the log must not hide the crash itself."""
    try:
        CRASH_LOG_DIR.mkdir(parents=True, exist_ok=True)
        stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", nodeid)[-150:]
        path = CRASH_LOG_DIR / f"{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}-{stem}-s{n}.log"
        parts = [
            f"test: {nodeid} (session {n})",
            f"saved: {time.strftime('%Y-%m-%d %H:%M:%S %Z')}",
            f"guest crash lines: {crash_lines or 'none'}",
            f"qemu: {died or 'alive at teardown'}",
            "",
        ]
        try:
            parts.append(safe_dump(session))
        except Exception as e:  # noqa: BLE001
            parts.append(f"(debug_dump failed: {e!r})")
        try:
            parts += ["", "=== full UART0 log ===", *safe_lines(session)]
        except Exception as e:  # noqa: BLE001
            parts.append(f"(UART0 lines unreadable: {e!r})")
        path.write_text(redact(session, "\n".join(parts)) + "\n", errors="replace")
        print(f"\nsaved the crashed session's UART log: {path}")
        return str(path)
    except Exception as e:  # noqa: BLE001
        return f"(could not save the UART log: {e!r})"


def _crash_lines(session) -> list[str]:
    """The guest's crash banner lines. DETECTION reads the session's own,
    unredacted lines, exactly as it did before redaction existed: a registered
    secret can share characters with a banner, and blanking them must never
    hide a crash. Only what is SHOWN of a detected line is redacted: it is the
    same line taken from `safe_lines` (index for index). If that cannot be
    produced the line is withheld, and still counted."""
    try:
        lines = session.lines()
    except Exception:  # noqa: BLE001 — a session that cannot be read is the
        return []  # close() path's problem, not this check's
    hits = [i for i, ln in enumerate(lines) if any(m in ln for m in _CRASH_MARKERS)]
    if not hits or not _secrets(session):
        return [lines[i].strip() for i in hits]
    try:
        safe = safe_lines(session)
        return [safe[i].strip() for i in hits]
    except Exception as e:  # noqa: BLE001
        return [f"(crash line withheld: it could not be redacted: {type(e).__name__})" for _ in hits]


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    rep = outcome.get_result()
    setattr(item, f"rep_{rep.when}", rep)
    _redact_report(item, rep)


def _redact_report(item, rep) -> None:
    """Blank every secret a session of this test registered from the
    failure text and the captured output before pytest prints or ships them
    (an assertion's operands, a guest line quoted in a message)."""
    factory = (getattr(item, "funcargs", None) or {}).get("qemu")
    sessions = getattr(factory, "sessions", None)
    if not sessions:
        return

    def redact_all(text: str) -> str:
        for s in sessions:
            text = redact(s, text)
        return text

    if rep.longrepr is not None:
        text = str(rep.longrepr)
        clean = redact_all(text)
        if clean != text:
            rep.longrepr = clean
    rep.sections = [(name, redact_all(body)) for name, body in rep.sections]


# --- secrets ---------------------------------------------------------------
#
# Kept here, not in qemu_harness/qemu_session.py: that file is a pinned copy
# of the C++ harness (tools/verify_harness_copy.py) and may not grow.
#
# The rule: no run of SECRET_RUN or more consecutive bytes of a registered
# secret survives, in any form, in any diagnostic. Over-blanking is fine.
#
# 1. BYTES FIRST. Everything the session captured is bytes (UART0 in `raw0`,
#    the motor wire in `tx_bytes`), and the session's own text (`lines`,
#    `audit_events`) is only a decoded copy of `raw0`. So with a secret
#    registered, the diagnostics are rebuilt from the bytes: every
#    SECRET_RUN-byte window of every secret is blanked in the raw bytes
#    (`redact_bytes`), and only then are they split into lines and decoded,
#    the way `QemuSession._reader0` does. No decoder ever sees a run, so no
#    decoding of one (replaced, split at a newline, folded into a neighbour's
#    character) has to be predicted. Matching left to right leaves less than
#    SECRET_RUN bytes of any longer run.
# 2. THEN THE TEXT FORMS, on the final string (`redact`): hex in either case
#    (plain, or with `0x`, `\x`, spaces, commas, colons, `_`, `-` between the
#    bytes), and each byte, or each UTF-8 character of the run, as itself or
#    as a Python escape (so a bytes repr, a str repr, or a mix).
#
# Text that exists ONLY as text (pytest's failure report and captured
# output, an exception's repr) gets `redact` alone: it is encoded to UTF-8
# and run through step 1, then step 2. That removes every run still intact in
# the text: bytes that some decoder already replaced with U+FFFD are gone
# from it, and what remains between them is there byte for byte. It does NOT
# cover an encoding nobody listed (base64, decimal, a UTF-16 dump), or a run
# that a text transformation broke up (wrapped lines, a stripped CR).
#
# The marker is punctuation on purpose: a secret that shared SECRET_RUN bytes
# with it would be "found" in the marker itself.
#
# Crash detection never reads redacted text (`_crash_lines`).

REDACTED = "<####>"
#: The shortest run of a secret's bytes that counts as a leak.
SECRET_RUN = 4
#: `QemuSession.debug_dump`'s tails.
_DUMP_TAIL_LINES, _DUMP_TAIL_TX, _DUMP_TAIL_AUDIT = 200, 2048, 40


def register_secret(session, secret: bytes) -> None:
    """Bytes no diagnostic of `session` may show: a provisioned OTA token, the
    key derived from it. Register BEFORE handing them to the guest. The
    teardown dump, the crash log and crash lines, and the failure report and
    captured output pytest prints are all passed through the redaction."""
    held = session.__dict__.setdefault("_scenario_secrets", [])
    if secret and bytes(secret) not in held:
        held.append(bytes(secret))
        session.__dict__.pop("_scenario_redactors", None)


def _secrets(session) -> list[bytes]:
    return list(getattr(session, "_scenario_secrets", ()))


def secret_byte_patterns(session) -> list[re.Pattern[bytes]]:
    """Each WHOLE secret as it can appear in raw output: its bytes, and its
    hex in either case, optionally separated. For asserting that the guest
    never printed one; redaction works on windows (`_redactors`)."""
    pats = []
    for sec in _secrets(session):
        pats.append(re.compile("[ :]?".join(f"{b:02x}" for b in sec).encode(), re.IGNORECASE))
        pats.append(re.compile(re.escape(sec)))
    return pats


def _trie(words, atom) -> str:
    """One regex matching any of `words`, each element rendered by `atom`. A
    trie, so a scan costs a few tests per position however many words there
    are. A word that starts with another is dropped: the shorter one already
    blanks it."""
    trie: dict = {}
    for w in words:
        node = trie
        for el in w:
            node = node.setdefault(el, {})
        node[None] = {}

    def emit(node: dict) -> str:
        if None in node:
            return ""
        return "(?:" + "|".join(atom(el) + emit(child) for el, child in sorted(node.items())) + ")"

    return emit(trie)


def _raw_atom(b: int) -> str:
    return f"\\x{b:02x}"


def _hex_atom(b: int) -> str:
    # The separators FOLLOW the digits, so the pattern starts on a literal.
    return rf"{b:02x}(?:[ \t,:_-]|0x|\\x)*"


def _text_atom(ch: str) -> str:
    """One character as text: itself, or as Python escapes it in a repr."""
    o = ord(ch)
    alts = {re.escape(ch), re.escape(repr(ch)[1:-1]), rf"\\U(?i:{o:08x})"}
    if o <= 0xFFFF:
        alts.add(rf"\\u(?i:{o:04x})")
    if o <= 0xFF:
        alts |= {rf"\\x(?i:{o:02x})", re.escape(repr(bytes([o]))[2:-1])}
    if ch in "'\"":
        alts.add(re.escape("\\" + ch))
    return "(?:" + "|".join(sorted(alts)) + ")"


def _text_windows(sec: bytes) -> set[str]:
    """The characters a run of `sec` can be shown as: each window's bytes as
    Latin-1 (one character a byte, which is also the bytes repr), and every
    shortest stretch of whole UTF-8 characters holding SECRET_RUN or more
    bytes (strict decoding only; no character is longer than 4 bytes)."""
    found = {sec[i : i + SECRET_RUN].decode("latin-1") for i in range(len(sec) - SECRET_RUN + 1)}
    for i in range(len(sec)):
        for j in range(i + SECRET_RUN, min(i + SECRET_RUN + 3, len(sec)) + 1):
            try:
                found.add(sec[i:j].decode("utf-8"))
                break
            except UnicodeDecodeError:
                pass
    return found


def _redactors(session) -> tuple[re.Pattern[bytes], re.Pattern[str]] | None:
    """(the raw-bytes pattern, the text-forms pattern) over every window of
    every secret, compiled once per session. None: nothing to redact."""
    if "_scenario_redactors" not in session.__dict__:
        secs = _secrets(session)
        windows = {sec[i : i + SECRET_RUN] for sec in secs for i in range(len(sec) - SECRET_RUN + 1)}
        texts = set().union(*map(_text_windows, secs))
        session.__dict__["_scenario_redactors"] = windows and (
            re.compile(_trie(windows, _raw_atom).encode()),
            re.compile(f"(?i:{_trie(windows, _hex_atom)})|{_trie(texts, _text_atom)}"),
        )
    return session.__dict__["_scenario_redactors"] or None


def _blank(m: re.Match):
    """The marker in place of a match. A newline inside the match stays, so
    blanked output keeps the line structure of what it was made from."""
    nl, mark = ("\n", REDACTED) if isinstance(m.group(), str) else (b"\n", REDACTED.encode())
    return nl.join([mark] * (m.group().count(nl) + 1))


def redact_bytes(session, raw: bytes) -> bytes:
    """`raw` with every run of SECRET_RUN or more secret bytes blanked."""
    pats = _redactors(session)
    return pats[0].sub(_blank, raw) if pats else raw


def redact(session, text: str) -> str:
    """`text` with every run blanked: the runs intact in its UTF-8 encoding,
    then the text forms (hex, Latin-1 characters, Python escapes)."""
    pats = _redactors(session)
    if not pats:
        return text
    raw = text.encode("utf-8", errors="surrogatepass")
    clean = pats[0].sub(_blank, raw)
    if clean != raw:
        text = clean.decode("utf-8", errors="replace")
    return pats[1].sub(_blank, text)


def safe_lines(session) -> list[str]:
    """`session.lines()`; with secrets registered, rebuilt from the raw UART0
    bytes with every run blanked BEFORE the split and the decode, which are
    `QemuSession._reader0`'s (b"\n", UTF-8 with replacement, trailing CR
    stripped; an unterminated tail is not a line yet). Blanking keeps
    newlines, so line N here is line N of `session.lines()`."""
    if not _redactors(session):
        return session.lines()
    raw = redact_bytes(session, session.raw0())
    lines = [ln.decode("utf-8", errors="replace").rstrip("\r") for ln in raw.split(b"\n")[:-1]]
    return redact(session, "\n".join(lines)).split("\n") if lines else []


def safe_dump(session) -> str:
    """`session.debug_dump()`; with secrets registered, the same dump built
    from the redacted bytes instead. The audit tail is re-read from the safe
    lines (the session's own is a decoded copy of the same UART bytes), so an
    audit line whose `QTAUDIT <n> ` prefix was blanked shows only among the
    UART lines. The stimulus line holds exception reprs: text only."""
    pats = _redactors(session)
    if not pats:
        return session.debug_dump()
    lines = safe_lines(session)
    tx = session.tx_bytes()
    audit = [f"{int(m.group(1))} {m.group(2)}" for ln in lines if (m := _QTAUDIT_RE.search(ln))]
    out = ["=== QemuSession dump: last UART0 lines ===", *lines[-_DUMP_TAIL_LINES:]]
    out.append(
        f"=== stimulus === pacer payloads sent={session._pacer_sent} "
        f"pacer_error={session._pacer_error!r} reader_error={session._reader_error!r}"
    )
    out.append(f"=== UART1 TX capture ({len(tx)} bytes, last {_DUMP_TAIL_TX}) ===")
    out.append(REDACTED.join(piece.hex(" ") for piece in pats[0].split(tx[-_DUMP_TAIL_TX:])))
    out.append("=== audit tail ===")
    out += audit[-_DUMP_TAIL_AUDIT:]
    return redact(session, "\n".join(out))
