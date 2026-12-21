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
            return []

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


#: A stand-in secret: distinctive, so a surviving copy cannot be a coincidence.
SECRET = bytes(range(0xA0, 0xC0))

#: A secret whose raw bytes are partly valid UTF-8: ASCII runs, a two-byte and
#: a three-byte character, bytes that can never start a character (0xFF,
#: 0xFE), a lone lead byte (0xC3 before ASCII), and a newline, which the UART
#: reader splits lines on. Decoded naively it would leave readable pieces.
RAW_SECRET = b"K3y-M@t" + b"\xff\xfe" + "\u00fcn\u20ac".encode() + b"\xc3Q7z" + b"\n" + b"w1Xr-9k" + b"\x80\xbf" + b"Zq"


def _survivors(secret: bytes) -> list[str]:
    """What a naive decode would leave readable of `secret`: every run of
    3+ characters between the reader's newline split and its U+FFFD."""
    text = secret.decode("utf-8", errors="replace")
    runs = [r for piece in text.split("\n") for r in piece.split("\ufffd")]
    return [r for r in runs if len(r) >= 3]


def _assert_nothing_recoverable(texts: list[str], secret: bytes) -> None:
    for text in texts:
        flat = text.lower().replace(" ", "").replace(":", "")
        if secret.hex() in flat or secret.decode("latin-1") in text:
            pytest.fail("a registered secret survived redaction", pytrace=False)
        if any(run in text for run in _survivors(secret)):
            pytest.fail("a readable piece of a registered secret survived redaction", pytrace=False)
        if repr(secret)[2:-1] in text:
            pytest.fail("a registered secret's bytes repr survived redaction", pytrace=False)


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
