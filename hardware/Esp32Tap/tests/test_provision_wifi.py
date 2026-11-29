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
