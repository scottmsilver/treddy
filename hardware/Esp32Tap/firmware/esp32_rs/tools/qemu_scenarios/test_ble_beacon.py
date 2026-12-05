"""Passive BLE Scan Response discovery beacon & zero-mDNS proof.

Esp32Tap replaces mDNS (`espressif/mdns`) with a 14-byte Manufacturer Specific
Data entry (`0xFFFF` + `"TRDY"` + v1 + flags + IPv4 + port) in the BLE Scan
Response of `"Treddy"`.

Two properties proven on the real guest:
1. After DHCP (`10.0.2.15`) + HTTPS `:8000` come up, the BLE beacon holds the
   exact wire bytes `ffff5452445901010a00020f1f40`, clears to `none` on
   `IP_EVENT_ETH_LOST_IP` (`QT lost_ip`), updates to a new lease on
   `IP_EVENT_ETH_GOT_IP` (`QT got_ip 192.168.1.194` ->
   `ffff545244590101c0a801c21f40`), and clears its dirty flag when advertising
   applies the scan response (`QT ble_adv_sim 0 0` + `QT ble_adv_start`).
2. Zero mDNS frames (`224.0.0.251`, UDP/5353) and zero IGMP joins for
   `224.0.0.251` (`01:00:5e:00:00:fb`) ever leave the guest's NIC.
"""

from __future__ import annotations

import re
import struct
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[3] / "tools"))

import ble_beacon  # noqa: E402
import mdnsq  # noqa: E402
import pytest  # noqa: E402

ESP32_RS = HERE.parents[1]
MDNS_MULTICAST_MAC_V4 = b"\x01\x00\x5e\x00\x00\xfb"  # 224.0.0.251
MDNS_MULTICAST_MAC_V6 = b"\x33\x33\x00\x00\x00\xfb"  # ff02::fb


@pytest.fixture
def net_capture():
    """Boot the net image with a pcap filter on the emulated NIC."""
    sessions = []

    def factory(**kw):
        s = mdnsq.MdnsCaptureSession(ESP32_RS, "build_qemu_test", net=True, **kw)
        sessions.append(s)
        return s

    yield factory
    for s in sessions:
        s.close()


def read_beacon(s) -> tuple[str, int]:
    line = s.cmd_ok("QT ble_beacon", timeout=20)
    m = re.search(r"mfg=([0-9a-f]+|none) dirty=([01])", line)
    assert m, f"unexpected ble_beacon output: {line!r}"
    return m.group(1), int(m.group(2))


def _pcap_frames(pcap: bytes) -> list[bytes]:
    if len(pcap) < 24:
        raise ValueError("truncated pcap")
    magic = struct.unpack("<I", pcap[:4])[0]
    if magic == 0xA1B2C3D4:
        endian = "<"
    elif magic == 0xD4C3B2A1:
        endian = ">"
    else:
        raise ValueError(f"not a pcap file (magic {magic:#x})")
    if struct.unpack(endian + "I", pcap[20:24])[0] != 1:
        raise ValueError("unexpected pcap linktype")
    frames: list[bytes] = []
    off = 24
    while off + 16 <= len(pcap):
        _ts, _us, caplen, _origlen = struct.unpack(endian + "IIII", pcap[off : off + 16])
        off += 16
        frames.append(pcap[off : off + caplen])
        off += caplen
    return frames


def test_ble_beacon_tracks_dhcp_lease_and_emits_zero_mdns(net_capture):
    s = net_capture()
    s.wait_log(r"discovery: BLE beacon active for 10\.0\.2\.15:8000", timeout=180)

    # 1. Boot lease (10.0.2.15:8000, https=True) encodes byte-for-byte.
    mfg, dirty = read_beacon(s)
    assert mfg == "ffff5452445901010a00020f1f40", (mfg, dirty)
    raw = bytes.fromhex(mfg)
    assert raw[:2] == b"\xff\xff"
    assert ble_beacon.decode_ble_beacon(raw[2:]) == (True, "10.0.2.15", 8000)

    # Applying advertising clears the dirty flag via the simulated BLE path.
    s.cmd_ok("QT ble_adv_sim 0 0", timeout=20)
    s.cmd_ok("QT ble_adv_start", timeout=20)
    mfg_after, dirty_after = read_beacon(s)
    assert mfg_after == mfg and dirty_after == 0, (mfg_after, dirty_after)

    # 2. Lost IP clears the scan response to empty so apps never see 0.0.0.0.
    mark = s.line_count()
    s.cmd_ok("QT lost_ip", timeout=20)
    s.wait_log(r"discovery: BLE beacon endpoint cleared on lost IP", timeout=30, since_line=mark)
    mfg_lost, dirty_lost = read_beacon(s)
    assert mfg_lost == "none" and dirty_lost == 1, (mfg_lost, dirty_lost)

    # 3. New DHCP lease (192.168.1.194) updates the scan response immediately.
    mark = s.line_count()
    s.cmd_ok("QT got_ip 192.168.1.194", timeout=20)
    s.wait_log(r"discovery: BLE beacon endpoint updated on new lease", timeout=30, since_line=mark)
    mfg_new, dirty_new = read_beacon(s)
    assert mfg_new == "ffff545244590101c0a801c21f40" and dirty_new == 1, (mfg_new, dirty_new)
    raw_new = bytes.fromhex(mfg_new)
    assert ble_beacon.decode_ble_beacon(raw_new[2:]) == (True, "192.168.1.194", 8000)

    # 3b. Explicit 0.0.0.0 lease event clears the beacon (never falls back to stale ipv4()).
    mark = s.line_count()
    s.cmd_ok("QT got_ip 0.0.0.0", timeout=20)
    s.wait_log(r"discovery: BLE beacon endpoint updated on new lease", timeout=30, since_line=mark)
    mfg_zero, dirty_zero = read_beacon(s)
    assert mfg_zero == "none" and dirty_zero == 1, (mfg_zero, dirty_zero)

    # 4. Wait one heartbeat and prove zero IPv4/IPv6 mDNS traffic on the wire.
    mark = s.line_count()
    s.wait_log(r"heartbeat uptime=\d+s", timeout=180, since_line=mark)
    pcap = s.flush_capture()
    frames = _pcap_frames(pcap)
    assert frames, "pcap captured zero Ethernet frames; capture filter broken"
    assert mdnsq.mdns_payloads(pcap) == [], "device transmitted mDNS UDP/5353 frames"
    assert "224.0.0.251" not in mdnsq.multicast_destinations(pcap)
    mdns_mac_frames = [
        f
        for f in frames
        if len(f) >= 6 and f[:6] in (MDNS_MULTICAST_MAC_V4, MDNS_MULTICAST_MAC_V6)
    ]
    assert not mdns_mac_frames, f"device sent {len(mdns_mac_frames)} frame(s) to mDNS multicast MAC"
