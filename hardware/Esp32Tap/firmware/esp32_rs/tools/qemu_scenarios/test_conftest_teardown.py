"""Regression tests for the `qemu` fixture's teardown verdict (conftest.py).

The real fixture runs inside a nested pytest (pytester) with QemuSession
swapped for a stand-in, so no emulator is booted. What is pinned:

  * a test body that PASSES, followed by the host QEMU dying with no guest
    crash banner, is reported as a FAILURE (a teardown error), not a pass;
  * a session the test closed on purpose is not a death;
  * a crash-log directory inside the checkout is refused;
  * a secret a test registered (`register_secret`, the BLE OTA token and its
    key) is blanked from every diagnostic the fixture and the report hook
    produce: the failure report, captured output, the teardown dump, the
    crash lines and the saved crash log. No run of 4 or more of its bytes
    survives, whatever the UART decoder made of them;
  * a registered secret never hides a guest crash banner.

The stand-in's lines and audit events are what the REAL `QemuSession._reader0`
makes of its UART bytes (`read_uart`), so the decoding under test is the
harness's own, not a copy of it.
"""

from __future__ import annotations

import importlib.util
import re
import textwrap
import threading
import types
from pathlib import Path

import pytest

pytest_plugins = ["pytester"]

CONFTEST = Path(__file__).resolve().parent / "conftest.py"


class _Sock:
    """A UART0 socket that delivers `data` in `chunk`-byte pieces, then EOF."""

    def __init__(self, data: bytes, chunk: int):
        self.chunks = [data[i : i + chunk] for i in range(0, len(data), chunk)]

    def recv(self, _n: int) -> bytes:
        return self.chunks.pop(0) if self.chunks else b""


def read_uart(session_cls, raw: bytes, chunk: int = 4096) -> tuple[list[str], list[tuple[int, str]]]:
    """(lines, audit events): what the real `QemuSession._reader0` makes of
    `raw` arriving in `chunk`-byte pieces."""
    st = types.SimpleNamespace(
        _stop=threading.Event(), _u0_lock=threading.Lock(), _raw0=bytearray(), _lines=[], _audit=[], _qtstates=[]
    )
    session_cls._reader0(st, _Sock(raw, chunk))
    assert bytes(st._raw0) == raw
    return st._lines, st._audit

INNER_CONFTEST = textwrap.dedent(
    f"""
    import importlib.util

    import pytest

    def load(name, path):
        spec = importlib.util.spec_from_file_location(name, path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod


    outer = load("esp32tap_scenarios_conftest", {str(CONFTEST)!r})
    read_uart = load("esp32tap_teardown_helpers", {str(Path(__file__).resolve())!r}).read_uart


    class FakeProc:
        def __init__(self):
            self.rc = None

        def poll(self):
            return self.rc


    # The real class, before it is swapped out: its debug_dump is the pinned
    # layout a test can apply to the stand-in.
    RealSession = outer.QemuSession


    class FakeSession:
        # Guest boot lines only: no crash banner is ever printed.
        RAW = b"esp32tap phase-1 safety core started\\nReturned from app_main()\\n"
        TX = b""
        CHUNK = 4096

        def __init__(self, *args, **kwargs):
            self.proc = FakeProc()
            self._reader_error = None
            self._pacer_error = None
            self._pacer_sent = 0
            self._closed = False

        def raw0(self):
            return self.RAW

        def lines(self):
            return read_uart(RealSession, self.RAW, self.CHUNK)[0]

        def tx_bytes(self):
            return self.TX

        def audit_events(self):
            return read_uart(RealSession, self.RAW, self.CHUNK)[1]

        def real_dump(self):
            return RealSession.debug_dump(self)

        def debug_dump(self):
            return "fake debug dump"

        def host_dies(self):
            # What a host QEMU segfault looks like (bd precor-9_3x-l012): the
            # process exits on a signal and UART1 is closed under the reader.
            self.proc.rc = -11
            self._reader_error = RuntimeError("UART1 capture socket closed by QEMU")

        def close(self):
            self._closed = True
            if self.proc.rc is None:
                self.proc.rc = 0


    outer.QemuSession = FakeSession


    @pytest.fixture(scope="session")
    def _verified_test_bundle():
        yield None


    qemu = outer.qemu
    pytest_runtest_makereport = outer.pytest_runtest_makereport
    """
)


def _load_conftest():
    spec = importlib.util.spec_from_file_location("esp32tap_scenarios_conftest_unit", CONFTEST)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_a_host_qemu_death_after_a_passing_body_fails_the_test(pytester, monkeypatch, tmp_path):
    monkeypatch.setenv("ESP32TAP_CRASH_LOG_DIR", str(tmp_path / "crashes"))
    pytester.makeconftest(INNER_CONFTEST)
    pytester.makepyfile(
        test_inner="""
        def test_body_passes_then_the_host_dies(qemu):
            s = qemu()
            s.host_dies()
            assert True
        """
    )
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider")
    result.assert_outcomes(passed=1, errors=1)
    assert result.ret != 0
    result.stdout.fnmatch_lines(["*the host QEMU died under the test (not closed by it)*"])
    result.stdout.fnmatch_lines(["*rc=-11*UART1 capture socket closed by QEMU*"])
    result.stdout.fnmatch_lines(["*full UART log: *"])
    # No guest banner was printed, so the verdict must not claim a guest crash.
    assert "AssertionError: the guest crashed" not in result.stdout.str()
    assert list((tmp_path / "crashes").glob("*.log")), "the dead session's UART log was not saved"


def test_a_session_the_test_closed_itself_is_not_a_death(pytester, monkeypatch, tmp_path):
    monkeypatch.setenv("ESP32TAP_CRASH_LOG_DIR", str(tmp_path / "crashes"))
    pytester.makeconftest(INNER_CONFTEST)
    pytester.makepyfile(
        test_inner="""
        def test_body_closes_its_own_session(qemu):
            s = qemu()
            s.close()
            assert s.proc.poll() == 0
        """
    )
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider")
    result.assert_outcomes(passed=1, errors=0)
    assert result.ret == 0
    assert not (tmp_path / "crashes").exists()


def test_a_crash_log_dir_inside_the_checkout_is_refused(tmp_path):
    mod = _load_conftest()
    for inside in (mod.REPO_ROOT, mod.REPO_ROOT / "crash-logs", mod.HERE / "logs" / ".." / "x"):
        with pytest.raises(ValueError, match="inside the checkout"):
            mod._crash_log_dir(str(inside))
    assert mod._crash_log_dir(str(tmp_path / "ok")) == (tmp_path / "ok").resolve()
    default = mod._crash_log_dir(None)
    assert mod.REPO_ROOT not in default.parents


def test_an_in_checkout_crash_log_dir_stops_the_run(pytester, monkeypatch):
    mod = _load_conftest()
    monkeypatch.setenv("ESP32TAP_CRASH_LOG_DIR", str(mod.REPO_ROOT / "crash-logs"))
    pytester.makeconftest(INNER_CONFTEST)
    pytester.makepyfile(test_inner="def test_never_runs(qemu):\n    pass\n")
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider")
    assert result.ret != 0
    assert "test_never_runs PASSED" not in result.stdout.str()
    assert "inside the checkout" in result.stdout.str() + result.stderr.str()


#: conftest.SECRET_RUN: the shortest run of a secret's bytes that is a leak.
SECRET_RUN = 4

#: A stand-in secret: distinctive, so a surviving copy cannot be a coincidence.
SECRET = bytes(range(0xA0, 0xC0))

#: A secret whose raw bytes are partly valid UTF-8: ASCII runs, a two-byte and
#: a three-byte character, bytes that can never start a character (0xFF,
#: 0xFE), a lone lead byte (0xC3 before ASCII), and a newline, which the UART
#: reader splits lines on. Decoded naively it would leave readable pieces.
RAW_SECRET = b"K3y-M@t" + b"\xff\xfe" + "ün€".encode() + b"\xc3Q7z" + b"\n" + b"w1Xr-9k" + b"\x80\xbf" + b"Zq"


def _leaks(text: str, secret: bytes) -> list[str]:
    """Which forms of which SECRET_RUN-byte windows of `secret` occur in
    `text` (names only, never the bytes): the bytes themselves in the text's
    UTF-8 encoding (whatever a decoder left intact of a run; also with each
    line break read as the console's CR LF, whose CR the UART reader
    strips), hex (any case, spaces and colons ignored), Latin-1, the Python
    bytes repr (quote escaped or not) and the str reprs (`repr`, `ascii`) of
    the Latin-1 and the UTF-8 reading. Written apart from
    conftest's redaction, so the check does not grade itself."""
    flat = re.sub(r"[ :]", "", text.lower())
    encoded = text.encode("utf-8", errors="surrogatepass")
    encoded += b"\0" + encoded.replace(b"\n", b"\r\n")
    found = []
    for i in range(len(secret) - SECRET_RUN + 1):
        w = secret[i : i + SECRET_RUN]
        forms = {
            "bytes": w in encoded,
            "hex": w.hex() in flat,
            "latin-1": w.decode("latin-1") in text,
            "latin-1 repr": repr(w.decode("latin-1"))[1:-1] in text,
            "bytes repr": repr(w)[2:-1] in text or repr(w)[2:-1].replace("\\'", "'") in text,
        }
        try:
            forms["utf-8 repr"] = repr(w.decode("utf-8"))[1:-1] in text
            forms["utf-8 ascii"] = ascii(w.decode("utf-8"))[1:-1] in text
        except UnicodeDecodeError:
            pass
        found += [f"{form} of window {i}" for form, hit in forms.items() if hit]
    return found


def _assert_nothing_recoverable(texts: list[str], secret: bytes) -> None:
    for text in texts:
        leaks = _leaks(text, secret)
        if leaks:
            pytest.fail(f"a run of {SECRET_RUN}+ secret bytes survived redaction: {leaks}", pytrace=False)


def _run_inner(pytester, monkeypatch, tmp_path, body: str):
    monkeypatch.setenv("ESP32TAP_CRASH_LOG_DIR", str(tmp_path / "crashes"))
    pytester.makeconftest(INNER_CONFTEST)
    pytester.makepyfile(test_inner=body)
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider", "-rA", "--tb=long")
    result.assert_outcomes(failed=1, errors=1)
    logs = list((tmp_path / "crashes").glob("*.log"))
    assert logs, "the crashed session's UART log was not saved"
    out = result.stdout.str() + result.stderr.str()
    return [out] + [log.read_text() for log in logs]


def _assert_redacted(texts: list[str], secret: bytes) -> None:
    """Nothing recoverable first (the claim), then that the redaction marker
    stands where the secret was, in the output and in every crash log."""
    _assert_nothing_recoverable(texts, secret)
    assert all(_load_conftest().REDACTED in text for text in texts)


def test_a_registered_secret_is_blanked_from_every_diagnostic(pytester, monkeypatch, tmp_path):
    texts = _run_inner(
        pytester,
        monkeypatch,
        tmp_path,
        f"""
        from conftest import outer


        def test_a_secret_reaches_every_diagnostic(qemu):
            s = qemu()
            secret = bytes.fromhex({SECRET.hex()!r})
            outer.register_secret(s, secret)
            # The guest printed it as hex (one line also a crash banner, so
            # the crash path runs) and in audit events (as text, as hex), the
            # motor wire carried it raw (the dump shows TX as spaced hex),
            # the body prints it and fails on its bytes repr.
            s.RAW = s.RAW + b"leak " + secret.hex().upper().encode() + b"\\n"
            s.RAW = s.RAW + b"Guru Meditation Error " + secret.hex(":").encode() + b"\\n"
            s.RAW = s.RAW + b"QTAUDIT 0 boot\\n"
            s.RAW = s.RAW + b"QTAUDIT 1 evt " + secret.decode("latin-1").encode() + b"\\n"
            s.RAW = s.RAW + b"QTAUDIT 2 hex " + secret[:6].hex().encode() + b"\\n"
            s.TX = b"[hmph:0]" + secret
            s.debug_dump = s.real_dump
            print("stdout " + secret.hex())
            assert secret == b"", secret
        """,
    )
    _assert_redacted(texts, SECRET)


def test_raw_secret_bytes_that_are_not_utf8_leave_nothing_readable(pytester, monkeypatch, tmp_path):
    """The guest prints the key's RAW bytes. The UART reader decodes them as
    UTF-8 with replacement and splits at the newline byte, which would leave
    readable runs; the dump and the crash log are rebuilt from the raw bytes
    with the secret blanked first, so none survives."""
    texts = _run_inner(
        pytester,
        monkeypatch,
        tmp_path,
        f"""
        from conftest import outer


        def test_raw_key_bytes_on_the_console(qemu):
            s = qemu()
            secret = bytes.fromhex({RAW_SECRET.hex()!r})
            outer.register_secret(s, secret)
            s.CHUNK = 5
            s.RAW = s.RAW + b"key " + secret + b" end\\n" + b"Guru Meditation Error " + secret + b"\\n"
            s.RAW = s.RAW + b"QTAUDIT 0 evt " + secret + b"\\n"
            s.debug_dump = s.real_dump
            # A naive decode really would leave readable pieces in the dump
            # (computed here, not spelled out: a literal would itself show
            # in the failure's source excerpt).
            naive = "\\n".join(s.lines())
            pieces = secret.decode("utf-8", errors="replace").replace("\\n", "\\ufffd").split("\\ufffd")
            assert any(len(pc) >= 3 and pc in naive for pc in pieces)
            assert False, "fail, so the dump is printed"
        """,
    )
    _assert_redacted(texts, RAW_SECRET)


#: A secret whose first 7 bytes are printable ASCII (each 4..7-byte prefix
#: decodes as UTF-8 too), then bytes that are not UTF-8 at all.
PREFIX_SECRET = b"Kx9#Q2&" + bytes(range(0xB0, 0xC9))


class _UnitSession:
    """A stand-in for QemuSession with only what the dump and the crash log
    read. Its lines and audit events come from the real reader (`read_uart`)
    and `debug_dump` is the real (pinned) one applied to it."""

    def __init__(self, mod, raw: bytes, tx: bytes = b"", chunk: int = 4096):
        self._mod, self.RAW, self.TX = mod, raw, tx
        self._lines, self._audit = read_uart(mod.QemuSession, raw, chunk)
        self._pacer_sent, self._pacer_error, self._reader_error = 0, None, None

    def raw0(self):
        return self.RAW

    def lines(self):
        return list(self._lines)

    def tx_bytes(self):
        return self.TX

    def audit_events(self):
        return list(self._audit)

    def debug_dump(self):
        return self._mod.QemuSession.debug_dump(self)


def _diagnostics(mod, s) -> tuple[str, list[str], str]:
    """(the dump, the crash lines, the saved crash log) of `s`."""
    crash = mod._crash_lines(s)
    path = Path(mod._save_crash_log("t::unit", 0, s, crash, None))
    return mod.safe_dump(s), crash, path.read_text()


def test_short_runs_of_a_secret_leave_nothing_in_the_dump_or_crash_log(tmp_path, monkeypatch):
    """Runs of 4 to 7 secret bytes (shorter than any whole-secret form) on
    the UART (raw, hex in both cases and separated, bytes repr, audit events,
    a crash banner) and on the motor wire. None survives in `safe_dump`, the
    crash lines or the saved crash log."""
    mod = _load_conftest()
    monkeypatch.setattr(mod, "CRASH_LOG_DIR", tmp_path / "crashes")
    sec = PREFIX_SECRET
    raw = b"esp32tap phase-1 safety core started\n"
    for n, run in enumerate([sec[:k] for k in range(4, 8)] + [sec[9:15], sec[3:9]], start=1):
        raw += b"raw " + run + b" end\n"
        raw += b"HEX " + run.hex().upper().encode() + b"\n"
        raw += b"sep " + run.hex(" ").encode() + b" / " + run.hex(":").encode() + b"\n"
        raw += b"c " + ", ".join(f"0x{b:02X}" for b in run).encode() + b"\n"
        raw += b"repr " + repr(run).encode() + b"\n"
        raw += b"QTAUDIT %d evt " % (3 * n) + run + b"\n"
        raw += b"QTAUDIT %d hex " % (3 * n + 1) + run.hex().encode() + b"\n"
        raw += b"QTAUDIT %d repr " % (3 * n + 2) + repr(run).encode() + b"\n"
    raw += b"Guru Meditation Error " + sec[:5] + b"\n"
    s = _UnitSession(mod, raw, tx=b"[hmph:0]" + sec[:5] + b"[inc:0]")
    mod.register_secret(s, sec)

    # The unredacted dump really does carry the runs (the check can see them).
    assert _leaks(s.debug_dump(), sec)

    dump, crash, log = _diagnostics(mod, s)
    texts = [dump, "\n".join(crash), log]
    _assert_nothing_recoverable(texts, sec)
    assert all(mod.REDACTED in text for text in texts)
    # The rest of the dump is still there: redaction blanks runs, not lines.
    assert "=== audit tail ===" in dump and " end" in dump and "Guru Meditation Error" in crash[0]


#: 32 bytes that are not UTF-8 as a whole, built so that a decoder emits a
#: replacement character WHILE it is already buffering the next character (a
#: lead byte straight before another lead byte: C3 E2, E2 C3, F0 9F C2), next
#: to bytes that never decode (FF, a lone 80 BF), a truncated character
#: (E2 82 before D0) and a CR LF, where the reader splits lines and drops
#: the CR.
SPLIT_SECRET = (
    b"\xc3\xe2\x82\xacx\xffQ\xe2\xc3\xa9zz\xf0\x9f\xc2\xb5m\x80\xbf\xe2\x82\xd0\x96k\r\n\xc3\xe2\x82\xacw7"
)
#: Bytes put around a run: each makes the decoder emit a replacement
#: character, alone or while it buffers the run's first character.
_NEIGHBOURS = [b"", b"\xff", b"\xc3", b"\xe2\x82", b"\xf0\x9f", b"\x80"]


@pytest.mark.parametrize("chunk", [1, 3, 7, 4096])
def test_invalid_utf8_runs_split_across_chunks_leave_no_run_of_four(tmp_path, monkeypatch, chunk):
    """Every run of 4 to 9 bytes of a secret that is not UTF-8, each between
    replacement-triggering bytes, arriving in pieces that split runs and
    characters: on plain lines, in audit events, in crash banners, and as the
    `repr` and `ascii` of their decoded text. No run of 4 survives in `safe_dump`, the crash lines or the saved crash log."""
    assert len(SPLIT_SECRET) == 32
    with pytest.raises(UnicodeDecodeError):
        SPLIT_SECRET.decode("utf-8")
    mod = _load_conftest()
    monkeypatch.setattr(mod, "CRASH_LOG_DIR", tmp_path / "crashes")
    sec = SPLIT_SECRET
    runs = [sec[i : i + k] for k in range(SECRET_RUN, 10) for i in range(len(sec) - k + 1)] + [sec]
    raw = b"esp32tap phase-1 safety core started\n"
    for n, run in enumerate(runs):
        pre, post = _NEIGHBOURS[n % 6], _NEIGHBOURS[(n // 6) % 6]
        raw += b"raw " + pre + run + post + b" end\n"
        raw += b"QTAUDIT %d evt " % n + pre + run + post + b"\n"
        shown = (pre + run + post).decode("utf-8", errors="replace")
        raw += b"str " + repr(shown).encode() + b" / " + ascii(shown).encode() + b"\n"
        if n % 7 == 0:
            raw += b"Guru Meditation Error " + pre + run + post + b"\n"
    s = _UnitSession(mod, raw, tx=b"[hmph:0]" + sec[5:11], chunk=chunk)
    mod.register_secret(s, sec)

    # The session's own dump does carry intact runs, in the decoded audit
    # tail too: the leak this guards against is real.
    own = s.debug_dump()
    assert any(leak.startswith("bytes of") for leak in _leaks(own[own.index("=== audit tail ===") :], sec))

    dump, crash, log = _diagnostics(mod, s)
    assert crash, "the banners were not detected"
    texts = [dump, "\n".join(crash), log]
    _assert_nothing_recoverable(texts, sec)
    assert all(mod.REDACTED in text for text in texts)


def test_with_no_run_present_the_safe_dump_is_the_sessions_own(tmp_path):
    """`safe_lines` and `safe_dump` rebuild the lines, the audit tail and the
    dump layout themselves; with a secret registered but nowhere in the data
    they must equal the pinned harness's own, byte for byte."""
    mod = _load_conftest()
    raw = b"boot \xff\xc3 caf\xc3\xa9 \xe2\x82\r\nQTAUDIT 007 relay on\r\nQTAUDIT 8 \xf0\x9f odd\nplain\n\nQTAUDIT 9 tail"
    raw += b"".join(b"QTAUDIT %d n\nline %d\n" % (n, n) for n in range(10, 260))
    for chunk in (1, 4096):
        s = _UnitSession(mod, raw + b"\nunterminated", tx=bytes(range(0x80)) * 18, chunk=chunk)
        s._reader_error = RuntimeError("UART1 capture socket closed by QEMU")
        mod.register_secret(s, SECRET)
        assert s.audit_events()[0] == (7, "relay on")
        assert mod.safe_lines(s) == s.lines()
        assert mod.safe_dump(s) == s.debug_dump()
        assert mod._crash_lines(s) == []


#: One realistic guest line per conftest._CRASH_MARKERS entry.
BANNER_LINES = [
    b"***ERROR*** A stack overflow in task httpd has been detected.",
    b"Guru Meditation Error: Core  0 panic'ed (LoadProhibited). Exception was unhandled.",
    b"E (5123) task_wdt: Task watchdog got triggered. The following tasks did not reset the watchdog in time:",
    b"assert failed: xQueueSemaphoreTake queue.c:1657 (( pxQueue ))",
]


def _banner_secrets(mod) -> dict[str, list[bytes]]:
    markers = [m.encode() for m in mod._CRASH_MARKERS]
    return {
        "each banner is a secret": markers,
        "one secret holds every banner": [b"|".join(markers)],
        "a secret inside each banner": [m[1:7] for m in markers],
        "a secret blanks the rest of the line": [ln[-12:] for ln in BANNER_LINES] + [b"***ERROR***", b"E (5123)"],
        "a secret runs across the line break": [BANNER_LINES[0][-6:] + b"\r\n" + BANNER_LINES[1][:6]],
        "whole lines are secrets": list(BANNER_LINES),
    }


def test_every_crash_banner_is_detected_whatever_secret_is_registered(tmp_path, monkeypatch):
    """Detection is as sensitive with secrets registered as without: the
    same banner lines are found when a secret shares characters with them,
    when redaction blanks part or all of a line, and when it cannot be
    rendered at all. What is SHOWN of each line is still redacted."""
    mod = _load_conftest()
    monkeypatch.setattr(mod, "CRASH_LOG_DIR", tmp_path / "crashes")
    assert len(BANNER_LINES) == len(mod._CRASH_MARKERS)
    raw = b"boot\r\n" + b"".join(ln + b"\r\nI (1) quiet line\r\n" for ln in BANNER_LINES)
    plain = mod._crash_lines(_UnitSession(mod, raw))
    assert plain == [ln.decode() for ln in BANNER_LINES]

    for name, secrets in _banner_secrets(mod).items():
        s = _UnitSession(mod, raw, chunk=5)
        for sec in secrets:
            # The one documented blind spot: a secret that shares a run with
            # the marker itself would be "found" in it.
            assert not _leaks(mod.REDACTED, sec)
            mod.register_secret(s, sec)
        dump, crash, log = _diagnostics(mod, s)
        assert len(crash) == len(plain), f"{name}: a registered secret hid a crash banner"
        for sec in secrets:
            _assert_nothing_recoverable([dump, "\n".join(crash), log], sec)
        assert mod.REDACTED in "\n".join(crash), name

    # A redaction that fails outright withholds the lines; it does not lose them.
    s = _UnitSession(mod, raw)
    mod.register_secret(s, b"Guru")
    monkeypatch.setattr(mod, "safe_lines", lambda _s: 1 / 0)
    withheld = mod._crash_lines(s)
    assert len(withheld) == len(plain) and all("withheld" in ln for ln in withheld)


def test_a_crash_under_a_passing_body_fails_the_test_with_its_banners_registered(pytester, monkeypatch, tmp_path):
    """The whole fixture: the body PASSES, the guest printed all four
    banners, and each banner's text is a registered secret. Teardown still
    fails the test for the crash, counts four lines and shows none of them."""
    monkeypatch.setenv("ESP32TAP_CRASH_LOG_DIR", str(tmp_path / "crashes"))
    pytester.makeconftest(INNER_CONFTEST)
    pytester.makepyfile(
        test_inner=f"""
        from conftest import outer


        def test_body_passes_while_the_guest_crashes(qemu):
            s = qemu()
            for marker in outer._CRASH_MARKERS:
                outer.register_secret(s, marker.encode())
            s.RAW = s.RAW + b"\\n".join({BANNER_LINES!r}) + b"\\n"
        """
    )
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider", "-rA", "--tb=long")
    result.assert_outcomes(passed=1, errors=1)
    out = result.stdout.str()
    mod = _load_conftest()
    assert "the guest crashed:" in out
    crashed = out[out.rindex("the guest crashed:") :].split("full UART log:")[0]
    assert crashed.count(mod.REDACTED) >= len(mod._CRASH_MARKERS)
    logs = list((tmp_path / "crashes").glob("*.log"))
    assert logs, "the crashed session's UART log was not saved"
    for text in [crashed, *(log.read_text() for log in logs)]:
        assert not [m for m in mod._CRASH_MARKERS if m in text], "a registered secret was shown"
