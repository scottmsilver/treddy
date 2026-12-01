"""Slice 3 proof: the device puts a REAL DNS-SD announcement on the wire.

Not "the firmware logged that it called mdns_service_add" — the Ethernet frames
the device transmits are captured with QEMU's `filter-dump` and the DNS records
inside them are decoded. Every field asserted here is one Android's
`NsdManager` uses, and each is checked against `deploy/treadmill.avahi-service`,
the record the Pi publishes, so that ONE discovery implementation finds either
box.

See mdnsq.py for why this is a capture rather than a query, and for the measured
reason a query cannot work through slirp.
"""

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import mdnsq  # noqa: E402
import pytest  # noqa: E402

ESP32_RS = HERE.parents[1]
SERVICE = "_treadmill._tcp.local"

# The responder announces on a timer, roughly 1 s / 2 s / 3 s of GUEST time
# after the service is added, and then stops until the TTL refresh. The capture
# runs from power-on, so all we have to do is not stop the guest too early.
#
# WAITING ON WALL TIME HERE WOULD BE AN INTERMITTENT WAITING TO HAPPEN: under
# xdist the emulator shares the machine with several other QEMUs, and guest time
# can lag wall time by a large factor. So we wait on the guest's own 5-second
# heartbeat instead. Two of them bound the announcement window in the same clock
# the announcements are scheduled by, whatever the host is doing.
HEARTBEATS_TO_WAIT = 2


@pytest.fixture
def mdns_capture():
    """Boot the net image with a pcap filter on the emulated NIC."""
    sessions = []

    def factory(**kw):
        s = mdnsq.MdnsCaptureSession(ESP32_RS, "build_qemu_test", net=True, **kw)
        sessions.append(s)
        return s

    yield factory
    for s in sessions:
        s.close()


def capture(session):
    """Wait for the advertisement, then stop the guest and read the pcap."""
    session.wait_log(r"mdns: _treadmill\._tcp on :8000", timeout=180)
    mark = session.line_count()
    for _ in range(HEARTBEATS_TO_WAIT):
        line = session.wait_log(r"heartbeat uptime=\d+s", timeout=180, since_line=mark)
        mark = session.line_count()
        assert line  # a heartbeat is guest-clock progress, not host-clock
    return session.flush_capture()


def by_type(records):
    out = {}
    for r in records:
        out.setdefault(r["type"], []).append(r)
    return out


def test_device_announces_a_real_dnssd_record(mdns_capture):
    s = mdns_capture()
    pcap = capture(s)

    payloads = mdnsq.mdns_payloads(pcap)
    assert payloads, "no mDNS frames were transmitted at all"

    # It is a MULTICAST announcement, not a reply to one listener. This is what
    # lets a browsing client see the device without asking.
    dests = mdnsq.multicast_destinations(pcap)
    assert "224.0.0.251" in dests, dests

    records = mdnsq.announced_records(pcap)
    groups = by_type(records)

    # (1) PTR — the service instance exists under the type the app browses for.
    ptrs = groups.get(mdnsq.TYPE_PTR, [])
    assert ptrs, f"no PTR record announced: {records}"
    inst = next((p["target"] for p in ptrs if p["name"] == SERVICE), None)
    assert inst is not None, f"no PTR for {SERVICE}: {records}"
    assert inst.endswith(SERVICE), inst

    # (2) SRV — the PORT. This is the number the app connects to, and it must
    # be 8000, matching <port>8000</port> in the Pi's Avahi record.
    srvs = groups.get(mdnsq.TYPE_SRV, [])
    assert srvs, f"no SRV record: {records}"
    srv = next((r for r in srvs if r["name"] == inst), None)
    assert srv is not None, f"no SRV for {inst}: {records}"
    assert srv["port"] == 8000, srv
    assert srv["target"].startswith("esp32tap"), srv

    # (3) TXT — scheme and path, byte-for-byte the Pi's two txt-records.
    #     `scheme=https` is only honest because the server really is TLS; the
    #     handshake itself is proven in test_tls.py.
    txts = groups.get(mdnsq.TYPE_TXT, [])
    assert txts, f"no TXT record: {records}"
    txt = next((r["txt"] for r in txts if r["name"] == inst), None)
    assert txt is not None, f"no TXT for {inst}: {records}"
    assert txt.get("scheme") == "https", txt
    assert txt.get("path") == "/", txt

    # (4) A — the SRV target resolves to the address DHCP actually handed out,
    #     so a client that follows the record reaches this device.
    addrs = {r["addr"] for r in groups.get(mdnsq.TYPE_A, []) if r["name"] == srv["target"]}
    assert addrs, f"no A record for {srv['target']}: {records}"
    assert "10.0.2.15" in addrs, addrs


def test_announced_record_matches_the_pi(mdns_capture):
    """The Pi's Avahi file is the contract; parse it and compare field by field.

    Hard-coding the expected values here would let the two drift apart silently,
    which is the entire failure mode this pairing exists to prevent.
    """
    import xml.etree.ElementTree as ET

    avahi = ESP32_RS.parents[3] / "deploy" / "treadmill.avahi-service"
    assert avahi.exists(), f"the Pi's service file is missing: {avahi}"
    root = ET.parse(avahi).getroot()
    svc = root.find("service")
    pi_type = svc.findtext("type")
    pi_port = int(svc.findtext("port"))
    pi_txt = dict(t.text.split("=", 1) for t in svc.findall("txt-record"))

    s = mdns_capture()
    records = mdnsq.announced_records(capture(s))
    groups = by_type(records)

    ptr = next(
        (r for r in groups.get(mdnsq.TYPE_PTR, []) if r["name"] == f"{pi_type}.local"),
        None,
    )
    assert ptr is not None, f"device does not advertise {pi_type}: {records}"
    inst = ptr["target"]

    srv = next((r for r in groups.get(mdnsq.TYPE_SRV, []) if r["name"] == inst), None)
    txt = next((r for r in groups.get(mdnsq.TYPE_TXT, []) if r["name"] == inst), None)
    assert srv is not None and txt is not None, records
    assert srv["port"] == pi_port, (srv["port"], pi_port)
    for k, v in pi_txt.items():
        assert txt["txt"].get(k) == v, (k, txt["txt"].get(k), v)


# --- a new lease is announced again (gap #47) --------------------------------
#
# A board's DHCP lease moved (192.168.1.84 -> .194) and every browsing client
# kept the old address: the responder announced once at boot and never again.
# slirp never changes the lease, so `QT got_ip` posts the IP_EVENT_ETH_GOT_IP
# the DHCP client posts on one. What is asserted is the WIRE: a second burst of
# announcements after the boot burst has gone quiet.

import struct  # noqa: E402

# The boot burst is spaced ~1 s apart; the trigger comes two heartbeats (10 s
# of guest time) after it, so the two bursts are separated by far more than this.
BURST_GAP_S = 4.0


def announcement_times(pcap):
    """Capture timestamps (s) of the device's DNS-SD announcements of our SRV."""
    endian = "<" if struct.unpack("<I", pcap[:4])[0] == 0xA1B2C3D4 else ">"
    head, off, out = pcap[:24], 24, []
    while off + 16 <= len(pcap):
        ts, us, caplen, _ = struct.unpack(endian + "IIII", pcap[off:off + 16])
        one = head + pcap[off:off + 16 + caplen]
        off += 16 + caplen
        for payload in mdnsq.mdns_payloads(one):
            if len(payload) < 12 or not struct.unpack("!H", payload[2:4])[0] & 0x8000:
                continue  # a query (probe), not an announcement
            try:
                recs = mdnsq.parse_records(payload)
            except (ValueError, struct.error, IndexError):
                continue
            if any(r["type"] == mdnsq.TYPE_SRV and r.get("port") == 8000 for r in recs):
                out.append(ts + us / 1e6)
    return sorted(out)


def test_a_new_lease_is_announced_again(mdns_capture):
    s = mdns_capture()
    s.wait_log(r"mdns: _treadmill\._tcp on :8000", timeout=180)
    mark = s.line_count()
    for _ in range(HEARTBEATS_TO_WAIT):  # let the boot burst finish
        s.wait_log(r"heartbeat uptime=\d+s", timeout=180, since_line=mark)
        mark = s.line_count()
    s.cmd_ok("QT got_ip")
    s.wait_log(r"mdns: re-announce queued on a new lease", timeout=60, since_line=mark)
    for _ in range(HEARTBEATS_TO_WAIT):
        s.wait_log(r"heartbeat uptime=\d+s", timeout=180, since_line=mark)
        mark = s.line_count()
    times = announcement_times(s.flush_capture())
    assert times, "no announcement was captured at all"
    gaps = [(b - a, i) for i, (a, b) in enumerate(zip(times, times[1:]), start=1)]
    later = [i for gap, i in gaps if gap >= BURST_GAP_S]
    assert later, f"only the boot burst was announced; times={times}"
    # The second burst carries the record a client needs: SRV on 8000 (checked
    # in announcement_times) for the same instance, after the quiet gap.
    assert len(times) - later[0] >= 1, times


# --- mDNS storm RX starvation (bd precor-9_3x-wxcs) --------------------------
#
# Every 300 s the router queries `_services._dns-sd._udp.local` and LAN hosts
# answer with ~70-105 multicast packets/s for ~5 s. Without early RX filtering,
# `espressif__mdns` pushes every foreign response pbuf onto its 16-deep action
# queue (drained by a prio-1 task), pinning ~24 KB of zero-copy RX buffers and
# starving TCP/TLS handshakes. Injecting 24 realistic 1350 B foreign responses
# through `esp_netif_receive` reproduces that exact heap/buffer cliff; our
# responder must drop them before they pin RX buffers while still answering
# real queries for `_treadmill._tcp.local`, `esp32tap.local`, and
# `_services._dns-sd._udp.local`.

import re  # noqa: E402


def response_packets_with_times(pcap):
    """Yield (timestamp_s, parsed_records) for every mDNS response packet."""
    endian = "<" if struct.unpack("<I", pcap[:4])[0] == 0xA1B2C3D4 else ">"
    head, off, out = pcap[:24], 24, []
    while off + 16 <= len(pcap):
        ts, us, caplen, _ = struct.unpack(endian + "IIII", pcap[off:off + 16])
        one = head + pcap[off:off + 16 + caplen]
        off += 16 + caplen
        for payload in mdnsq.mdns_payloads(one):
            if len(payload) < 12 or not struct.unpack("!H", payload[2:4])[0] & 0x8000:
                continue
            try:
                recs = mdnsq.parse_records(payload)
            except (ValueError, struct.error, IndexError):
                continue
            out.append((ts + us / 1e6, recs))
    return sorted(out, key=lambda item: item[0])


def test_mdns_storm_does_not_pin_rx_buffers_and_still_answers_queries(mdns_capture):
    s = mdns_capture()
    s.wait_log(r"mdns: _treadmill\._tcp on :8000", timeout=180)
    mark = s.line_count()
    for _ in range(HEARTBEATS_TO_WAIT):  # let the boot burst finish
        s.wait_log(r"heartbeat uptime=\d+s", timeout=180, since_line=mark)
        mark = s.line_count()

    # (1) Foreign mDNS response storm (24 x 1350 B, matching storm_replay.py).
    # Unfiltered: 16 pbufs stay pinned on mdns_action_queue -> drop > 20 KB.
    # Filtered: dropped immediately in _udp_recv -> drop < 8 KB, filtered == 24.
    line = s.cmd_ok("QT mdns_storm 24")
    m = re.search(
        r"sent=(\d+)\s+before=(\d+)\s+min_free=(\d+)\s+drop=(\d+)\s+filtered=(\d+)\s+passed=(\d+)",
        line,
    )
    assert m, f"unexpected mdns_storm output: {line!r}"
    sent, _before, _min_free, drop, filtered, passed = (int(m.group(i)) for i in range(1, 7))
    assert sent == 24, f"expected 24 frames injected, got {line!r}"
    assert drop < 8192, (
        f"foreign mDNS storm pinned {drop} B of RX buffers on mdns_action_queue "
        f"({line!r}); expected < 8192 B"
    )
    assert filtered == 24 and passed == 0, (
        f"expected all 24 foreign storm packets filtered before action_queue, got {line!r}"
    )

    # (2) Real queries after the quiet gap pass the filter and elicit wire replies;
    # unrelated queries (_airplay) are filtered out.
    for kind in ("treadmill", "host", "dnssd"):
        qline = s.cmd_ok(f"QT mdns_query {kind}")
        assert "passed=1" in qline and "filtered=0" in qline, (kind, qline)
    fline = s.cmd_ok("QT mdns_query foreign")
    assert "filtered=1" in fline and "passed=0" in fline, fline
    for _ in range(HEARTBEATS_TO_WAIT):
        s.wait_log(r"heartbeat uptime=\d+s", timeout=180, since_line=mark)
        mark = s.line_count()

    pcap = s.flush_capture()
    pkts = response_packets_with_times(pcap)
    assert pkts, "no mDNS response captured at all"
    times = [ts for ts, _ in pkts]
    later = [i for i, (a, b) in enumerate(zip(times, times[1:]), start=1) if b - a >= BURST_GAP_S]
    assert later, f"no post-storm replies captured after boot burst; times={times}"
    post_gap_recs = [r for _, recs in pkts[later[0]:] for r in recs]
    assert any(
        r["type"] == mdnsq.TYPE_SRV and r.get("port") == 8000 and r["name"].endswith(SERVICE)
        for r in post_gap_recs
    ), f"no post-storm SRV reply for {SERVICE}: {post_gap_recs}"
    assert any(
        r["type"] == mdnsq.TYPE_A and r["name"].lower() == "esp32tap.local" and r.get("addr") == "10.0.2.15"
        for r in post_gap_recs
    ), f"no post-storm A reply for esp32tap.local: {post_gap_recs}"
    assert any(
        r["type"] == mdnsq.TYPE_PTR
        and r["name"] == "_services._dns-sd._udp.local"
        and r["target"] == SERVICE
        for r in post_gap_recs
    ), f"no post-storm _services._dns-sd._udp.local PTR reply: {post_gap_recs}"
