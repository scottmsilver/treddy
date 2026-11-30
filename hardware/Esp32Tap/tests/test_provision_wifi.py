"""tools/provision_wifi.py refuses credentials the firmware cannot use and keeps the password to itself."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "firmware" / "esp32_rs" / "tools"))

import provision_wifi  # noqa: E402


@pytest.mark.parametrize(
    "ssid, password",
    [
        ("", "longenough"),                 # no SSID
        ("x" * 33, "longenough"),           # wifi_sta_config_t.ssid is 32 bytes
        ("net", "short"),                   # WPA2 passphrase under 8
        ("net", "p" * 64),                  # 64 characters that are not a hex key
        ("net", "p" * 65),                  # past the field entirely
    ],
)
def test_unusable_credentials_are_refused_before_anything_is_written(tmp_path, ssid, password) -> None:
    out = tmp_path / "nvs.bin"
    with pytest.raises(SystemExit):
        provision_wifi.build(ssid, password, out)
    assert not out.exists()


def test_a_64_hex_digit_key_is_accepted(tmp_path, monkeypatch) -> None:
    # What Raspberry Pi Imager stores, and what ESP-IDF decodes as a PMK.
    calls = []
    monkeypatch.setattr(provision_wifi.subprocess, "run", lambda *a, **k: calls.append((a, k)) or Path(a[0][-2]).touch())
    provision_wifi.build("net", "ab" * 32, tmp_path / "nvs.bin")
    assert calls


def test_children_never_inherit_the_password(monkeypatch) -> None:
    monkeypatch.setenv("ESP32TAP_WIFI_PASS", "secret-value")
    assert "ESP32TAP_WIFI_PASS" not in provision_wifi.child_env()
    assert os.environ["ESP32TAP_WIFI_PASS"] == "secret-value"


def test_the_written_image_is_owner_only(tmp_path, monkeypatch) -> None:
    out = tmp_path / "nvs.bin"
    monkeypatch.setattr(provision_wifi.subprocess, "run", lambda *a, **k: out.write_bytes(b"\xff" * 16))
    provision_wifi.build("net", "longenough", out)
    assert out.stat().st_mode & 0o777 == 0o600


# --- re-provisioning keeps everything that is not the Wi-Fi network ----------
#
# FIXTURE: tests/fixtures/nvs_provisioned.bin was built with ESP-IDF's own NVS
# generator (esp-idf-nvs-partition-gen 0.4.0, format V2, 0x6000 bytes) from the
# values in DEVICE_STATE plus an old network, so the reader is checked against
# the real on-flash layout rather than against a writer of our own. The values
# are deterministic stand-ins, not secrets: a 4500-byte "certificate" (a blob
# that spans pages), a key, a profile, the coach key and URL, one integer.

import csv  # noqa: E402
import hashlib  # noqa: E402
import importlib.util  # noqa: E402
import struct  # noqa: E402
import subprocess  # noqa: E402

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "nvs_provisioned.bin"
OLD_PASS = "old-passphrase"
NEW_PASS = "new-passphrase"
COACH_KEY = "fixture-coach-key-not-a-secret"


def det(label: str, n: int) -> bytes:
    b, i = b"", 0
    while len(b) < n:
        b += hashlib.sha256(f"{label}:{i}".encode()).digest()
        i += 1
    return b[:n]


DEVICE_STATE = [
    ("tls_cert", "hex2bin", det("cert", 4500)),
    ("tls_key", "hex2bin", det("key", 241)),
    ("profile", "hex2bin", det("profile", 96)),
    ("coach_key", "string", COACH_KEY),
    ("coach_url", "string", "https://coach.invalid/v1"),
    ("boot_count", "u32", 4242),
]


def as_dict(parsed):
    return {ns: {k: (kind, v) for k, kind, v in entries} for ns, entries in parsed}


def fake_tools(monkeypatch, board: bytes | None = None):
    """Mock esptool and the NVS generator. Returns the call log: each argv, and
    after each generator call the CSV rows it was given."""
    log = []

    def fake_run(argv, **kw):
        log.append(("argv", argv))
        assert "ESP32TAP_WIFI_PASS" not in kw.get("env", {})
        if "read-flash" in argv:
            assert argv[-3:-1] == [hex(provision_wifi.NVS_OFFSET), hex(provision_wifi.NVS_SIZE)]
            Path(argv[-1]).write_bytes(board)
        elif "esp_idf_nvs_partition_gen" in argv:
            with open(argv[4], newline="") as f:
                log.append(("table", list(csv.reader(f))))
            Path(argv[5]).write_bytes(b"\xff" * 16)
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(provision_wifi.subprocess, "run", fake_run)
    return log


def tables(log):
    return [v for kind, v in log if kind == "table"]


def test_the_reader_finds_every_namespace_in_a_real_partition() -> None:
    got = as_dict(provision_wifi.read_nvs(FIXTURE.read_bytes()))
    assert got["esp32tap"] == {k: (kind, v) for k, kind, v in DEVICE_STATE}
    assert got["net"] == {"ssid": ("string", "OldNetwork"), "pass": ("string", OLD_PASS)}


def test_reprovisioning_keeps_the_identity_profile_and_coach_key(tmp_path, monkeypatch) -> None:
    log = fake_tools(monkeypatch)
    provision_wifi.build("NewNetwork", NEW_PASS, tmp_path / "nvs.bin", FIXTURE.read_bytes())
    (rows,) = tables(log)
    assert rows[0] == ["key", "type", "encoding", "value"]
    assert [r[0] for r in rows if r[1] == "namespace"] == ["esp32tap", "net"]
    by_ns, ns = {}, None
    for key, typ, enc, value in rows[1:]:
        if typ == "namespace":
            ns = key
            continue
        by_ns.setdefault(ns, {})[key] = (enc, value)
    want = {k: (kind, v.hex() if kind == "hex2bin" else str(v)) for k, kind, v in DEVICE_STATE}
    assert by_ns["esp32tap"] == want
    assert by_ns["net"] == {"ssid": ("string", "NewNetwork"), "pass": ("string", NEW_PASS)}
    assert not any(OLD_PASS in cell for row in rows for cell in row), "the old password was carried over"


def test_an_open_network_drops_the_old_password(tmp_path, monkeypatch) -> None:
    log = fake_tools(monkeypatch)
    provision_wifi.build("OpenNet", "", tmp_path / "nvs.bin", FIXTURE.read_bytes())
    (rows,) = tables(log)
    net = rows[[r[0] for r in rows].index("net"):]
    assert [r[0] for r in net] == ["net", "ssid"], net


def _mark_erased(image: bytearray, key: bytes) -> None:
    """Erase the entry for `key` the way nvs_flash does: its bitmap bits to 00."""
    for page in range(0, len(image), 4096):
        for i in range(126):
            off = page + 64 + i * 32
            if image[off + 8:off + 24].split(b"\0", 1)[0] == key:
                for j in range(i, i + image[off + 2]):
                    image[page + 32 + j // 4] &= ~(0b11 << ((j % 4) * 2)) & 0xFF
                return
    raise AssertionError(f"{key!r} not in the fixture")


def test_an_erased_entry_is_not_carried_over() -> None:
    image = bytearray(FIXTURE.read_bytes())
    _mark_erased(image, b"coach_key")
    got = as_dict(provision_wifi.read_nvs(bytes(image)))
    assert "coach_key" not in got["esp32tap"]
    assert got["esp32tap"]["tls_key"] == ("hex2bin", det("key", 241))


def _entry_offset(image: bytes, key: bytes, typ: int) -> int:
    for page in range(0, len(image), 4096):
        for i in range(126):
            off = page + 64 + i * 32
            if image[off + 1] == typ and image[off + 8:off + 24].split(b"\0", 1)[0] == key:
                return off
    raise AssertionError(f"{key!r} type {typ:#x} not in the fixture")


@pytest.mark.parametrize("key, typ, byte", [
    (b"tls_key", 0x48, 4),     # the blob's index entry: header CRC
    (b"tls_cert", 0x42, 4),    # one of the certificate's chunks: header CRC
    (b"coach_key", 0x21, 32),  # the coach key string: its data (data CRC)
])
def test_a_damaged_entry_is_dropped_as_the_firmware_would_and_named(key, typ, byte, tmp_path, monkeypatch, capsys) -> None:
    # Two codex rounds: SKIPPING a damaged entry silently lost the key, and
    # REFUSING one refused the power-loss states nvs_flash itself recovers (a
    # header marked written before its payload, chunks written before their
    # index). What the device reads after such an image is what nvs_flash
    # keeps, so that is what is carried over, and every dropped key is NAMED
    # (never its value) so the loss is not silent.
    image = bytearray(FIXTURE.read_bytes())
    image[_entry_offset(image, key, typ) + byte] ^= 0x01
    dropped: list[str] = []
    got = as_dict(provision_wifi.read_nvs(bytes(image), dropped))
    assert key.decode() not in got["esp32tap"]
    assert key.decode() in dropped
    for other, kind, value in DEVICE_STATE:
        if other != key.decode():
            assert got["esp32tap"][other] == (kind, value)
    log = fake_tools(monkeypatch)
    provision_wifi.build("NewNetwork", NEW_PASS, tmp_path / "nvs.bin", bytes(image))
    assert tables(log)
    err = capsys.readouterr().err
    assert key.decode() in err and "dropped" in err
    for secret in (OLD_PASS, NEW_PASS, COACH_KEY):
        assert secret not in err


def test_a_terminal_that_cannot_hide_the_password_is_refused(monkeypatch) -> None:
    import getpass
    import warnings

    def echoing(prompt=""):
        warnings.warn("Can not control echo on the terminal.", getpass.GetPassWarning)
        return "typed-in-the-clear"

    monkeypatch.delenv("ESP32TAP_WIFI_PASS", raising=False)
    monkeypatch.setattr(provision_wifi.getpass, "getpass", echoing)
    with pytest.raises(SystemExit) as e:
        provision_wifi.main(["--ssid", "NewNetwork", "--out", "/dev/null"])
    assert "ESP32TAP_WIFI_PASS" in str(e.value)


def test_a_blank_partition_reads_as_empty() -> None:
    assert provision_wifi.read_nvs(b"\xff" * 0x6000) == []


def test_a_partition_that_does_not_parse_is_refused_without_echoing_values(tmp_path, monkeypatch) -> None:
    log = fake_tools(monkeypatch)
    image = bytearray(FIXTURE.read_bytes())
    struct.pack_into("<I", image, 28, 0)  # the first page's header CRC
    with pytest.raises(SystemExit) as e:
        provision_wifi.build("NewNetwork", NEW_PASS, tmp_path / "nvs.bin", bytes(image))
    msg = str(e.value)
    assert "does not parse" in msg
    for secret in (OLD_PASS, NEW_PASS, COACH_KEY):
        assert secret not in msg
    assert not tables(log), "an image was generated from a partition that did not parse"


def test_the_board_is_read_before_it_is_written_and_nothing_secret_is_printed(monkeypatch, capsys) -> None:
    log = fake_tools(monkeypatch, board=FIXTURE.read_bytes())
    monkeypatch.setenv("ESP32TAP_WIFI_PASS", NEW_PASS)
    assert provision_wifi.main(["--ssid", "NewNetwork", "--port", "/dev/null"]) == 0
    verbs = [next(v for v in ("read-flash", "esp_idf_nvs_partition_gen", "write-flash") if v in argv)
             for kind, argv in log if kind == "argv"]
    assert verbs == ["read-flash", "esp_idf_nvs_partition_gen", "write-flash"], verbs
    (rows,) = tables(log)
    assert ["esp32tap", "namespace", "", ""] in rows
    out = capsys.readouterr()
    for secret in (OLD_PASS, NEW_PASS, COACH_KEY):
        assert secret not in out.out + out.err


def test_fresh_does_not_read_the_board(monkeypatch) -> None:
    log = fake_tools(monkeypatch)
    monkeypatch.setenv("ESP32TAP_WIFI_PASS", NEW_PASS)
    assert provision_wifi.main(["--ssid", "NewNetwork", "--port", "/dev/null", "--fresh"]) == 0
    assert not any("read-flash" in argv for kind, argv in log if kind == "argv")
    (rows,) = tables(log)
    assert [r[0] for r in rows if r[1] == "namespace"] == ["net"]


@pytest.mark.skipif(importlib.util.find_spec("esp_idf_nvs_partition_gen") is None,
                    reason="ESP-IDF's NVS generator is not installed")
def test_round_trip_through_the_real_generator(tmp_path) -> None:
    out = tmp_path / "nvs.bin"
    provision_wifi.build("NewNetwork", NEW_PASS, out, FIXTURE.read_bytes())
    got = as_dict(provision_wifi.read_nvs(out.read_bytes()))
    assert got["esp32tap"] == {k: (kind, v) for k, kind, v in DEVICE_STATE}
    assert got["net"] == {"ssid": ("string", "NewNetwork"), "pass": ("string", NEW_PASS)}
