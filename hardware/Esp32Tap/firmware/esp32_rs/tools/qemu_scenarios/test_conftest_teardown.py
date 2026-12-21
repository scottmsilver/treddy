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
    crash lines and the saved crash log.
"""

from __future__ import annotations

import importlib.util
import re
import textwrap
from pathlib import Path

import pytest

pytest_plugins = ["pytester"]

CONFTEST = Path(__file__).resolve().parent / "conftest.py"

INNER_CONFTEST = textwrap.dedent(
    f"""
    import importlib.util

    import pytest

    spec = importlib.util.spec_from_file_location("esp32tap_scenarios_conftest", {str(CONFTEST)!r})
    outer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(outer)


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
        AUDIT = []

        def __init__(self, *args, **kwargs):
            self.proc = FakeProc()
            self._reader_error = None
            self._pacer_error = None
            self._pacer_sent = 0
            self._closed = False

        def raw0(self):
            return self.RAW

        def lines(self):
            # As QemuSession._reader0: split on b"\\n", UTF-8 with
            # replacement, trailing CR stripped.
            return [ln.decode("utf-8", errors="replace").rstrip("\\r") for ln in self.RAW.split(b"\\n")[:-1]]

        def tx_bytes(self):
            return self.TX

        def audit_events(self):
            return list(self.AUDIT)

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
RAW_SECRET = b"K3y-M@t" + b"\xff\xfe" + "\u00fcn\u20ac".encode() + b"\xc3Q7z" + b"\n" + b"w1Xr-9k" + b"\x80\xbf" + b"Zq"


def _leaks(text: str, secret: bytes) -> list[str]:
    """Which forms of which SECRET_RUN-byte windows of `secret` occur in
    `text` (names only, never the bytes): hex (any case, spaces and colons
    ignored), Latin-1, strict UTF-8 where the window decodes, the Python
    bytes repr (quote escaped or not) and the str reprs. Written apart from
    conftest's redaction, so the check does not grade itself."""
    flat = re.sub(r"[ :]", "", text.lower())
    found = []
    for i in range(len(secret) - SECRET_RUN + 1):
        w = secret[i : i + SECRET_RUN]
        forms = {
            "hex": w.hex() in flat,
            "latin-1": w.decode("latin-1") in text,
            "latin-1 repr": repr(w.decode("latin-1"))[1:-1] in text,
            "bytes repr": repr(w)[2:-1] in text or repr(w)[2:-1].replace("\\'", "'") in text,
        }
        try:
            u = w.decode("utf-8")
        except UnicodeDecodeError:
            pass
        else:
            forms["utf-8"] = u in text
            forms["utf-8 repr"] = repr(u)[1:-1] in text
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
    assert all("<redacted secret>" in text for text in texts)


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
            # the crash path runs), the motor wire carried it raw (the dump
            # shows TX as spaced hex), the body prints it and fails on its
            # bytes repr.
            s.RAW = s.RAW + b"leak " + secret.hex().upper().encode() + b"\\n"
            s.RAW = s.RAW + b"Guru Meditation Error " + secret.hex(":").encode() + b"\\n"
            s.TX = b"[hmph:0]" + secret
            s.AUDIT = [(0, "boot"), (1, "evt " + secret.decode("latin-1")), (2, "hex " + secret[:6].hex())]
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
            s.RAW = s.RAW + b"key " + secret + b" end\\n" + b"Guru Meditation Error " + secret + b"\\n"
            s.AUDIT = [(0, "evt " + secret.decode("utf-8", errors="replace"))]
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
    read; `debug_dump` is the real (pinned) one applied to it."""

    def __init__(self, mod, raw: bytes, tx: bytes, audit: list[tuple[int, str]]):
        self._mod, self.RAW, self.TX, self.AUDIT = mod, raw, tx, audit
        self._pacer_sent, self._pacer_error, self._reader_error = 0, None, None

    def raw0(self):
        return self.RAW

    def lines(self):
        return [ln.decode("utf-8", errors="replace").rstrip("\r") for ln in self.RAW.split(b"\n")[:-1]]

    def tx_bytes(self):
        return self.TX

    def audit_events(self):
        return list(self.AUDIT)

    def debug_dump(self):
        return self._mod.QemuSession.debug_dump(self)


def test_short_runs_of_a_secret_leave_nothing_in_the_dump_or_crash_log(tmp_path, monkeypatch):
    """Runs of 4 to 7 secret bytes (shorter than any whole-secret form) on
    the UART (raw, hex in both cases and separated, bytes repr, a crash
    banner), in the audit tail (decoded, hex, repr) and on the motor wire.
    None survives in `safe_dump`, the crash lines or the saved crash log."""
    mod = _load_conftest()
    monkeypatch.setattr(mod, "CRASH_LOG_DIR", tmp_path / "crashes")
    sec = PREFIX_SECRET
    raw = b"esp32tap phase-1 safety core started\n"
    audit = [(0, "boot")]
    for n, run in enumerate([sec[:k] for k in range(4, 8)] + [sec[9:15], sec[3:9]], start=1):
        raw += b"raw " + run + b" end\n"
        raw += b"HEX " + run.hex().upper().encode() + b"\n"
        raw += b"sep " + run.hex(" ").encode() + b" / " + run.hex(":").encode() + b"\n"
        raw += b"repr " + repr(run).encode() + b"\n"
        audit += [
            (3 * n, "evt " + run.decode("utf-8", errors="replace")),
            (3 * n + 1, "hex " + run.hex()),
            (3 * n + 2, "repr " + repr(run)),
        ]
    raw += b"Guru Meditation Error " + sec[:5] + b"\n"
    s = _UnitSession(mod, raw, b"[hmph:0]" + sec[:5] + b"[inc:0]", audit)
    mod.register_secret(s, sec)

    # The unredacted dump really does carry the runs (the check can see them).
    assert _leaks(s.debug_dump(), sec)

    dump = mod.safe_dump(s)
    crash = mod._crash_lines(s)
    path = Path(mod._save_crash_log("t::short_runs", 0, s, crash, None))
    texts = [dump, "\n".join(crash), path.read_text()]
    _assert_nothing_recoverable(texts, sec)
    assert all(mod.REDACTED in text for text in texts)
    # The rest of the dump is still there: redaction blanks runs, not lines.
    assert "=== audit tail ===" in dump and " end" in dump and "Guru Meditation Error" in crash[0]
