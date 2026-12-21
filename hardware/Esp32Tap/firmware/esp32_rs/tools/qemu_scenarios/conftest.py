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

import codecs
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
from qemu_session import QemuSession, _verify_current  # noqa: E402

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
    try:
        lines = safe_lines(session)
    except Exception:  # noqa: BLE001 — a session that cannot be read is the
        return []  # close() path's problem, not this check's
    return [redact(session, ln.strip()) for ln in lines if any(m in ln for m in _CRASH_MARKERS)]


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
# The rule: no run of SECRET_RUN or more consecutive bytes of a secret
# survives, in any form, in any diagnostic. Every form is therefore blanked
# window by window: each SECRET_RUN-byte window of the secret, as raw bytes,
# as hex (either case, optionally separated), as a Python bytes repr, as
# Latin-1 text and as UTF-8 text (and those texts' reprs). Scanning left to
# right replaces a longer run window after window, so what is left of any run
# is shorter than SECRET_RUN bytes.
#
# Two layers, because the session's text is DECODED: `QemuSession._reader0`
# splits UART0 on b"\n" and decodes each line as UTF-8 with replacement, so a
# secret's raw bytes can come out split across lines, partly replaced, partly
# intact. Whatever the dump and the crash log show of the UART is therefore
# rebuilt here from the raw bytes with the windows blanked BEFORE that decode
# (`safe_lines`, `safe_dump`). Text that only exists as text (the failure
# report, captured output, the dump's TX hex and audit tail) is blanked as
# text (`redact`).

REDACTED = "<redacted secret>"
#: The shortest run of a secret's bytes that counts as a leak.
SECRET_RUN = 4
#: `QemuSession.debug_dump`'s layout (pinned bytes, so this cannot drift
#: silently): its first section is the UART0 tail, up to the stimulus line.
_DUMP_HEAD = "=== QemuSession dump: last UART0 lines ==="
_DUMP_AFTER_LINES = "\n=== stimulus ==="
_DUMP_TAIL_LINES = 200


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


def _windows(sec: bytes) -> list[bytes]:
    return [sec[i : i + SECRET_RUN] for i in range(len(sec) - SECRET_RUN + 1)]


def _hex_regex(w: bytes) -> str:
    return "[ :]?".join(f"{b:02x}" for b in w)


def _bytes_repr_regex(w: bytes) -> str:
    """`w` as Python renders bytes (`b'\\xa0A\\n...'`): one fragment per byte,
    the quote escaped or not."""
    parts = []
    for b in w:
        alts = {repr(bytes([b]))[2:-1]}
        if b == 0x27:
            alts.add("\\'")
        parts.append("(?:" + "|".join(re.escape(a) for a in sorted(alts)) + ")")
    return "".join(parts)


def _utf8_windows(raw: bytes) -> set[str]:
    """Every shortest run of characters that `raw` decodes to (UTF-8 with
    replacement, as the UART reader decodes) and that stands for at least
    SECRET_RUN of its bytes, unless it is only U+FFFD (which keeps nothing
    of the bytes it replaced). A character is charged with every byte the
    decoder consumed to emit it, so the count errs towards more blanking."""
    dec = codecs.getincrementaldecoder("utf-8")(errors="replace")
    chars: list[tuple[str, int, int]] = []
    start = 0
    for i in range(len(raw) + 1):
        out = dec.decode(raw[i : i + 1], final=i == len(raw))
        end = min(i + 1, len(raw))
        chars += [(ch, start, end) for ch in out]
        if out:
            start = end
    found = set()
    for a in range(len(chars)):
        for b in range(a + 1, len(chars) + 1):
            if chars[b - 1][2] - chars[a][1] >= SECRET_RUN:
                text = "".join(ch for ch, _, _ in chars[a:b])
                if text.strip("\ufffd"):
                    found.add(text)
                break
    return found


def _decoded_windows(sec: bytes) -> set[str]:
    """Every window of `sec` as text a diagnostic may hold: Latin-1, and
    UTF-8 with replacement (also with up to 3 bytes off either end, which a
    neighbouring byte can fold into its own character, and per piece between
    newline bytes, where the reader splits lines), each also as Python's
    `repr` renders it."""
    texts = {w.decode("latin-1") for w in _windows(sec)}
    for pc in [sec] + [pc.rstrip(b"\r") for pc in sec.split(b"\n")]:
        n = len(pc)
        for k in range(4):
            for m in range(4):
                texts |= _utf8_windows(pc[k : n - m])
    return texts | {repr(text)[1:-1] for text in texts}


def _trie_regex(words) -> str:
    """One regex matching any of `words`, longest first at each position (a
    trie, so a few hundred literals cost a few character tests per
    position)."""
    trie: dict = {}
    for w in words:
        node = trie
        for ch in w:
            node = node.setdefault(ch, {})
        node[""] = {}

    def emit(node: dict) -> str:
        alts = [re.escape(ch) + emit(child) for ch, child in sorted(node.items()) if ch != ""]
        if not alts:
            return ""
        body = alts[0] if len(alts) == 1 else "(?:" + "|".join(alts) + ")"
        return "(?:" + body + ")?" if "" in node else body

    return emit(trie)


def _redactors(session) -> tuple[list[re.Pattern[bytes]], list[re.Pattern[str]]]:
    """(byte patterns, text patterns) over every window of every secret,
    compiled once per session."""
    cached = session.__dict__.get("_scenario_redactors")
    if cached is not None:
        return cached
    secs = _secrets(session)
    windows = [w for sec in secs for w in _windows(sec)]
    texts = set().union(*(_decoded_windows(sec) for sec in secs)) if secs else set()
    byte_pats: list[re.Pattern[bytes]] = []
    text_pats: list[re.Pattern[str]] = []
    if windows:  # a pattern from no words would match everywhere
        hexes = "|".join(sorted({_hex_regex(w) for w in windows}))
        reprs = "|".join(sorted({_bytes_repr_regex(w) for w in windows}))
        raw = _trie_regex({w.decode("latin-1") for w in windows}).encode("latin-1")
        byte_pats = [re.compile(hexes.encode(), re.IGNORECASE), re.compile(raw)]
        text_pats = [re.compile(hexes, re.IGNORECASE), re.compile(reprs, re.IGNORECASE)]
    if texts:
        text_pats.append(re.compile(_trie_regex(texts)))
    session.__dict__["_scenario_redactors"] = (byte_pats, text_pats)
    return byte_pats, text_pats


def redact_bytes(session, raw: bytes) -> bytes:
    if not _secrets(session):
        return raw
    for pat in _redactors(session)[0]:
        raw = pat.sub(REDACTED.encode(), raw)
    return raw


def redact(session, text: str) -> str:
    if not _secrets(session):
        return text
    for pat in _redactors(session)[1]:
        text = pat.sub(REDACTED, text)
    return text


def safe_lines(session) -> list[str]:
    """`session.lines()`; with secrets registered, rebuilt from the raw UART0
    bytes (`raw0`) with every secret blanked first, then split and decoded
    exactly as `QemuSession._reader0` does (b"\n", UTF-8 with replacement,
    trailing CR stripped; an unterminated tail is not a line yet)."""
    if not _secrets(session):
        return session.lines()
    raw = redact_bytes(session, session.raw0())
    lines = [ln.decode("utf-8", errors="replace").rstrip("\r") for ln in raw.split(b"\n")[:-1]]
    return [redact(session, ln) for ln in lines]


def safe_dump(session) -> str:
    """`session.debug_dump()`; with secrets registered, its UART0 section is
    replaced by `safe_lines` and the rest (stimulus, TX hex, audit tail) is
    redacted as text. A dump not in the pinned layout is withheld whole
    rather than guessed at."""
    if not _secrets(session):
        return session.debug_dump()
    dump = session.debug_dump()
    cut = dump.find(_DUMP_AFTER_LINES)
    if not dump.startswith(_DUMP_HEAD) or cut < 0:
        return "=== QemuSession dump withheld: secrets are registered and the dump is not in the pinned layout ==="
    return "\n".join([_DUMP_HEAD, *safe_lines(session)[-_DUMP_TAIL_LINES:]]) + redact(session, dump[cut:])
