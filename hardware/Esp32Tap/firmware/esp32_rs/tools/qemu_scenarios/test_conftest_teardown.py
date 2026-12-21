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


    class FakeSession:
        # Guest boot lines only: no crash banner is ever printed.
        LINES = ["esp32tap phase-1 safety core started", "Returned from app_main()"]

        def __init__(self, *args, **kwargs):
            self.proc = FakeProc()
            self._reader_error = None
            self._closed = False

        def lines(self):
            return list(self.LINES)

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


def test_a_registered_secret_is_blanked_from_every_diagnostic(pytester, monkeypatch, tmp_path):
    monkeypatch.setenv("ESP32TAP_CRASH_LOG_DIR", str(tmp_path / "crashes"))
    pytester.makeconftest(INNER_CONFTEST)
    pytester.makepyfile(
        test_inner=f"""
        from conftest import outer


        def test_a_secret_reaches_every_diagnostic(qemu):
            s = qemu()
            secret = bytes.fromhex({SECRET.hex()!r})
            outer.register_secret(s, secret)
            # The guest printed it (one line also a crash banner, so the
            # crash path runs), the dump carries it in the TX capture's
            # spaced form, the body prints it and fails on it.
            s.LINES = s.LINES + ["leak " + secret.hex().upper(), "Guru Meditation Error " + secret.hex(":")]
            s.debug_dump = lambda: "dump " + secret.hex(" ")
            print("stdout " + secret.hex())
            assert secret.hex() == "", secret.hex()
        """
    )
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider", "-rA", "--tb=long")
    result.assert_outcomes(failed=1, errors=1)
    logs = list((tmp_path / "crashes").glob("*.log"))
    assert logs, "the crashed session's UART log was not saved"
    out = result.stdout.str() + result.stderr.str()
    texts = [out] + [log.read_text() for log in logs]
    for text in texts:
        flat = text.lower().replace(" ", "").replace(":", "")
        if SECRET.hex() in flat or SECRET.decode("latin-1") in text:
            pytest.fail("a registered secret survived redaction", pytrace=False)
    assert "<redacted secret>" in out
    assert all("<redacted secret>" in log.read_text() for log in logs)
