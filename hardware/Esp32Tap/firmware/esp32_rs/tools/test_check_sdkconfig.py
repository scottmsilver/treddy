#!/usr/bin/env python3
"""check_sdkconfig.py: the production rules and the BLE-only network rules."""

from __future__ import annotations

from pathlib import Path

import check_sdkconfig


def minimal_passing(rules: dict) -> dict[str, str]:
    """The smallest generated sdkconfig the production rules accept."""
    values = dict(rules["REQUIRED_SDKCONFIG"])
    values["CONFIG_FREERTOS_HZ"] = "1000"
    return values


def write(path: Path, values: dict[str, str], extra: str = "") -> Path:
    path.write_text("".join(f"{k}={v}\n" for k, v in values.items()) + extra, encoding="utf-8")
    return path


def test_minimal_config_passes_production_and_ble_only(tmp_path: Path) -> None:
    rules = check_sdkconfig.load_rules()
    sdk = write(tmp_path / "sdkconfig", minimal_passing(rules))
    assert check_sdkconfig.check(sdk, rules, allow_qemu=False) == []
    assert check_sdkconfig.check(sdk, rules, allow_qemu=False, ble_only=True) == []


def test_not_set_comments_count_as_off(tmp_path: Path) -> None:
    rules = check_sdkconfig.load_rules()
    off = "".join(f"# {k} is not set\n" for k in check_sdkconfig.BLE_ONLY_FORBIDDEN)
    sdk = write(tmp_path / "sdkconfig", minimal_passing(rules), off)
    assert check_sdkconfig.check(sdk, rules, allow_qemu=False, ble_only=True) == []


def test_ble_only_rejects_every_network_key(tmp_path: Path) -> None:
    rules = check_sdkconfig.load_rules()
    for key in (
        "CONFIG_ESP_COEX_SW_COEXIST_ENABLE",
        "CONFIG_MBEDTLS_TLS_ENABLED",
        "CONFIG_MBEDTLS_TLS_SERVER",
        "CONFIG_MBEDTLS_TLS_CLIENT",
        "CONFIG_MBEDTLS_DYNAMIC_BUFFER",
        "CONFIG_ESP_HTTPS_SERVER_ENABLE",
        "CONFIG_HTTPD_WS_SUPPORT",
        "CONFIG_ETH_USE_OPENETH",
    ):
        values = minimal_passing(rules)
        values[key] = "y"
        sdk = write(tmp_path / f"{key}.sdkconfig", values)
        problems = check_sdkconfig.check(sdk, rules, allow_qemu=False, ble_only=True)
        assert problems == [f"{key}=y is forbidden in a BLE-only image"], key
        # Not a production-safety rule: the plain check leaves it alone.
        assert check_sdkconfig.check(sdk, rules, allow_qemu=False) == [], key


def test_cli_flag_reaches_the_check(tmp_path: Path, capsys) -> None:
    rules = check_sdkconfig.load_rules()
    values = minimal_passing(rules)
    values["CONFIG_ESP_COEX_SW_COEXIST_ENABLE"] = "y"
    sdk = write(tmp_path / "sdkconfig", values)
    assert check_sdkconfig.main([str(sdk), "--label", "hardware"]) == 0
    assert check_sdkconfig.main([str(sdk), "--label", "hardware", "--ble-only"]) == 1
    assert "CONFIG_ESP_COEX_SW_COEXIST_ENABLE=y is forbidden" in capsys.readouterr().out
