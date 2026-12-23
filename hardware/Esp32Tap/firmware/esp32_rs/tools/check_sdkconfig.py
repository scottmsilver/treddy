#!/usr/bin/env python3
"""Gate a GENERATED sdkconfig against the firmware's safety rules.

Checks the file ESP-IDF generated, not sdkconfig.defaults: a defaults line
Kconfig ignores, or a symbol that defaults on, is exactly what goes wrong. The
case that prompted it is CONFIG_ESP_DEBUG_OCDAWARE, which defaults to =y: with it
on, the panic handler can halt for a debugger instead of resetting, so GPIO21
stays driven and the relay stays energized.

Runs inside the ESP-IDF build container, so standard library only.

Not checked: whether the brownout threshold suits this board. That needs the
measured minimum +3V3 of the production build (PLAN "Exact production artifact
identity"), which has not been measured, so the script prints it as OUTSTANDING.

Usage:
    check_sdkconfig.py <generated-sdkconfig> [--label NAME] [--allow-qemu] [--ble-only]

--allow-qemu relaxes exactly the keys sdkconfig.defaults.qemu deliberately
flips for the TEST image (panic print-reboot, so a harness dump shows why a
guest died). The test image is never flashed to hardware; the production
image is checked with no relaxations at all.
"""

from __future__ import annotations

import argparse
from pathlib import Path

REQUIRED_SDKCONFIG = {
    "CONFIG_IDF_TARGET": '"esp32s3"',
    "CONFIG_IDF_TARGET_ARCH_XTENSA": "y",
    "CONFIG_IDF_TARGET_ESP32S3": "y",
    "CONFIG_ESP_TASK_WDT_EN": "y",
    "CONFIG_ESP_TASK_WDT_INIT": "y",
    "CONFIG_ESP_TASK_WDT_TIMEOUT_S": "2",
    "CONFIG_ESP_TASK_WDT_PANIC": "y",
    "CONFIG_ESP_SYSTEM_PANIC_SILENT_REBOOT": "y",
    "CONFIG_ESP_BROWNOUT_DET": "y",
    "CONFIG_ESP_COREDUMP_ENABLE_TO_NONE": "y",
    "CONFIG_APPTRACE_DEST_NONE": "y",
    "CONFIG_APPTRACE_DEST_UART_NONE": "y",
    # INFO. Debug logging inside ESP-IDF components is compiled out.
    "CONFIG_LOG_MAXIMUM_LEVEL": "3",
}
FORBIDDEN_ENABLED_SDKCONFIG = (
    "CONFIG_ESP_SYSTEM_PANIC_PRINT_HALT",
    "CONFIG_ESP_SYSTEM_PANIC_PRINT_REBOOT",
    "CONFIG_ESP_SYSTEM_PANIC_GDBSTUB",
    "CONFIG_ESP_SYSTEM_GDBSTUB_RUNTIME",
    "CONFIG_ESP_DEBUG_OCDAWARE",
    "CONFIG_ESP_DEBUG_STUBS_ENABLE",
    "CONFIG_ESP_COREDUMP_ENABLE",
    "CONFIG_APPTRACE_SV_ENABLE",
    "CONFIG_APPTRACE_GCOV_ENABLE",
)
PANIC_SELECTORS = (
    "CONFIG_ESP_SYSTEM_PANIC_PRINT_HALT",
    "CONFIG_ESP_SYSTEM_PANIC_PRINT_REBOOT",
    "CONFIG_ESP_SYSTEM_PANIC_SILENT_REBOOT",
    "CONFIG_ESP_SYSTEM_PANIC_GDBSTUB",
)
COREDUMP_SELECTORS = (
    "CONFIG_ESP_COREDUMP_ENABLE_TO_FLASH",
    "CONFIG_ESP_COREDUMP_ENABLE_TO_UART",
    "CONFIG_ESP_COREDUMP_ENABLE_TO_NONE",
)
APPTRACE_PRIMARY_SELECTORS = (
    "CONFIG_APPTRACE_DEST_JTAG",
    "CONFIG_APPTRACE_DEST_NONE",
)
APPTRACE_UART_SELECTORS = (
    "CONFIG_APPTRACE_DEST_UART0",
    "CONFIG_APPTRACE_DEST_UART1",
    "CONFIG_APPTRACE_DEST_UART2",
    "CONFIG_APPTRACE_DEST_USB_CDC",
    "CONFIG_APPTRACE_DEST_UART_NONE",
)
OPTIONAL_ZERO_SDKCONFIG = (
    "CONFIG_ESP_SYSTEM_PANIC_REBOOT_DELAY_SECONDS",
    "CONFIG_ESP_COREDUMP_UART_DELAY",
    "CONFIG_APPTRACE_ONPANIC_HOST_FLUSH_TMO",
)

# The network stack this firmware no longer has (it is BLE-only). Checked with
# --ble-only, on every image that carries the radio (hw, hwproxy, qemu-test),
# against the GENERATED sdkconfig: a defaults line Kconfig ignores is exactly
# how Wi-Fi coexistence stayed on while sdkconfig.defaults.hw asked for Wi-Fi
# off. `CONFIG_ESP_WIFI_ENABLED` is deliberately NOT here: it has no prompt
# (`default y if SOC_WIFI_SUPPORTED`, esp_wifi/Kconfig), so no sdkconfig can
# turn it off on an S3. That the Wi-Fi DRIVER is absent is asserted on the
# linked image instead (tools/build.sh, "no-wifi").
BLE_ONLY_FORBIDDEN = (
    # Software Wi-Fi/BT coexistence: links the coex library and makes the BT
    # controller call coex_init/coex_enable. Only meaningful with Wi-Fi.
    "CONFIG_ESP_COEX_SW_COEXIST_ENABLE",
    # TLS (the retired HTTPS server and coach client) and its session tuning.
    "CONFIG_MBEDTLS_TLS_ENABLED",
    "CONFIG_MBEDTLS_TLS_SERVER",
    "CONFIG_MBEDTLS_TLS_CLIENT",
    "CONFIG_MBEDTLS_DYNAMIC_BUFFER",
    # The retired HTTPS server, its /ws, and the QEMU Ethernet NIC.
    "CONFIG_ESP_HTTPS_SERVER_ENABLE",
    "CONFIG_HTTPD_WS_SUPPORT",
    "CONFIG_ETH_USE_OPENETH",
)

# Keys the QEMU-TEST image is allowed to differ on, and only it.
QEMU_RELAXED_REQUIRED = ("CONFIG_ESP_SYSTEM_PANIC_SILENT_REBOOT",)
QEMU_RELAXED_FORBIDDEN = ("CONFIG_ESP_SYSTEM_PANIC_PRINT_REBOOT",)


def parse_sdkconfig(path: Path) -> dict[str, str]:
    """KEY=VALUE lines; `# ... is not set` comments mean 'absent'."""
    values: dict[str, str] = {}
    for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        # Rejected, not last-wins: `X=y` then `X=n` must not hide a forbidden key.
        if key in values:
            raise SystemExit(f"check_sdkconfig: FAIL ({path}) — duplicate sdkconfig key " f"{key} at line {number}")
        values[key] = value
    return values


def check(path: Path, *, allow_qemu: bool, ble_only: bool = False) -> list[str]:
    values = parse_sdkconfig(path)
    problems: list[str] = []

    for key, expected in REQUIRED_SDKCONFIG.items():
        if allow_qemu and key in QEMU_RELAXED_REQUIRED:
            continue
        if values.get(key) != expected:
            problems.append(f"require {key}={expected} (got {values.get(key)!r})")

    for key in FORBIDDEN_ENABLED_SDKCONFIG:
        if allow_qemu and key in QEMU_RELAXED_FORBIDDEN:
            continue
        if values.get(key) == "y":
            problems.append(f"{key}=y is forbidden")

    for key in OPTIONAL_ZERO_SDKCONFIG:
        if key in values and values[key] != "0":
            problems.append(f"{key} must be absent or zero (got {values[key]!r})")

    targets = sorted(
        key
        for key, value in values.items()
        if key.startswith("CONFIG_IDF_TARGET_") and not key.startswith("CONFIG_IDF_TARGET_ARCH_") and value == "y"
    )
    if targets != ["CONFIG_IDF_TARGET_ESP32S3"]:
        problems.append(f"target selector must be exactly ESP32S3 (got {targets})")

    def exact(choices, expected, label):
        enabled = sorted(k for k in choices if values.get(k) == "y")
        if enabled != [expected]:
            problems.append(f"{label} must select only {expected} (got {enabled})")

    # Panic behaviour: production must be exactly SILENT_REBOOT. The QEMU-test
    # image is allowed PRINT_REBOOT (sdkconfig.defaults.qemu flips it so a
    # harness dump shows WHY a guest died) — but it must still select EXACTLY
    # ONE, and it must still be a reboot. Skipping the check for --allow-qemu
    # would let a config with NO panic selector, or with a HALT/GDBSTUB
    # selector alongside, pass; PRINT_HALT and GDBSTUB never release the relay.
    panic_allowed = ["CONFIG_ESP_SYSTEM_PANIC_SILENT_REBOOT"]
    if allow_qemu:
        panic_allowed.append("CONFIG_ESP_SYSTEM_PANIC_PRINT_REBOOT")
    panic_on = sorted(k for k in PANIC_SELECTORS if values.get(k) == "y")
    if len(panic_on) != 1 or panic_on[0] not in panic_allowed:
        problems.append(f"panic behavior must select exactly one of {panic_allowed} " f"(got {panic_on})")
    exact(
        COREDUMP_SELECTORS,
        "CONFIG_ESP_COREDUMP_ENABLE_TO_NONE",
        "core dump destination",
    )
    exact(
        APPTRACE_PRIMARY_SELECTORS,
        "CONFIG_APPTRACE_DEST_NONE",
        "apptrace destination",
    )
    exact(
        APPTRACE_UART_SELECTORS,
        "CONFIG_APPTRACE_DEST_UART_NONE",
        "apptrace UART destination",
    )

    if values.get("CONFIG_FREERTOS_HZ") != "1000":
        problems.append(f"require CONFIG_FREERTOS_HZ=1000 (got {values.get('CONFIG_FREERTOS_HZ')!r})")
    if ble_only:
        for key in BLE_ONLY_FORBIDDEN:
            if values.get(key) == "y":
                problems.append(f"{key}=y is forbidden in a BLE-only image")
    return problems


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("sdkconfig", type=Path)
    ap.add_argument("--label", default="")
    ap.add_argument("--allow-qemu", action="store_true")
    ap.add_argument(
        "--ble-only",
        action="store_true",
        help="also forbid the retired network stack (Wi-Fi coexistence, TLS, httpd)",
    )
    args = ap.parse_args(argv)

    label = args.label or str(args.sdkconfig)
    problems = check(args.sdkconfig, allow_qemu=args.allow_qemu, ble_only=args.ble_only)
    if problems:
        print(f"check_sdkconfig: FAIL ({label})")
        for p in problems:
            print(f"  - unsafe sdkconfig: {p}")
        return 1
    kind = "qemu-test" if args.allow_qemu else "production"
    if args.ble_only:
        kind += ", BLE-only"
    print(f"check_sdkconfig: OK ({label}, {kind} rules)")
    if not args.allow_qemu:
        print(
            "check_sdkconfig: OUTSTANDING — the brownout threshold is not checked: it "
            "needs the measured minimum +3V3 of the production build."
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
