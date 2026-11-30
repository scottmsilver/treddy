#!/usr/bin/env python3
"""Replay the LAN's mDNS response storm at a board and measure what it costs
(bd precor-9_3x-wxcs).

Every 300 s the house router asks `_services._dns-sd._udp.local` and every host
on the LAN answers: ~5 s of multicast at 70-105 packets/s. Board 1's fresh TLS
handshakes that overlap one go unanswered for 3-5 s and are refused "over
budget"; ship_check reports SSLZeroReturnError. This script makes that storm on
demand, from the host it runs on, while it

  * holds one app-like /ws open (appsim.live_ws; its stack answers the
    board's PINGs), and
  * opens fresh TLS connections one after another (GET /api/status), each
    timed: handshake, first response byte, or the error,

and captures the board's TCP traffic with tcpdump (sudo -n) to measure, from
the wire, the longest time the board went without acknowledging the /ws
client's bytes. That is an upper bound on how long the board went unable to
HEAR the app: `reqbudget::conn::WS_HEARD_US` (7 s) is when it stops renewing
the app's 4 s manual lease (`MANUAL_LEASE_US`), so about 10-11 s unheard holds a
walking user's belt at zero.

It never commands the belt: GET /api/status and a /ws only.

  uv run --no-project --with websocket-client python storm_replay.py HOST \
      [--storms 3] [--rate 100] [--secs 5] [--calm 20] [--pcap out.pcap]

Exit status: 0 = GREEN (every fresh connection answered, the /ws never went
unheard for WS_HEARD_US), 1 = RED, 2 = could not run.
"""

from __future__ import annotations

import argparse
import os
import random
import re
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from appsim import live_ws  # noqa: E402

MDNS_GROUP, MDNS_PORT = "224.0.0.251", 5353
WS_HEARD_S = 7.0  # reqbudget::conn::WS_HEARD_US (APP_SILENCE_US 10 s - lease 4 s + 1 s tick)
LEASE_S = 4.0  # safety_core MANUAL_LEASE_US
MAX_PACKETS_PER_STORM = 1000  # a bound on what one storm may put on the LAN
CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE


def mdns_response(rng: random.Random) -> bytes:
    """One mDNS response like the storm's: a few PTR/SRV-shaped answers for a
    made-up service instance, 100-450 bytes. Names are random so no real
    host's records are impersonated and nothing caches them usefully."""
    def name(*labels: str) -> bytes:
        out = b""
        for lab in labels:
            b = lab.encode()
            out += bytes([len(b)]) + b
        return out + b"\x00"

    inst = "storm-%06x" % rng.getrandbits(24)
    svc = rng.choice(["_googlecast", "_airplay", "_raop", "_spotify-connect", "_hap", "_companion-link"])
    answers = []
    for _ in range(rng.randint(1, 4)):
        rdata = name(inst + "-" + "x" * rng.randint(0, 40), svc, "_tcp", "local")
        answers.append(name(svc, "_tcp", "local") + struct.pack(">HHIH", 12, 1, 120, len(rdata)) + rdata)
    txt = b"".join(bytes([n]) + b"k" * n for n in [rng.randint(8, 60) for _ in range(rng.randint(0, 4))]) or b"\x00"
    answers.append(name(inst, svc, "_tcp", "local") + struct.pack(">HHIH", 16, 0x8001, 4500, len(txt)) + txt)
    header = struct.pack(">HHHHHH", 0, 0x8400, 0, len(answers), 0, 0)
    return header + b"".join(answers)


def storm(rate: float, secs: float, seed: int) -> int:
    rng = random.Random(seed)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 255)
    n = min(int(rate * secs), MAX_PACKETS_PER_STORM)
    t0 = time.monotonic()
    for i in range(n):
        s.sendto(mdns_response(rng), (MDNS_GROUP, MDNS_PORT))
        delay = t0 + (i + 1) / rate - time.monotonic()
        if delay > 0:
            time.sleep(delay)
    s.close()
    return n


def fresh(host: str, port: int, timeout: float) -> tuple[str, float, float]:
    """(outcome, handshake s, total s) for one fresh connection."""
    t0 = time.monotonic()
    hs = -1.0
    try:
        with socket.create_connection((host, port), timeout=timeout) as raw:
            with CTX.wrap_socket(raw, server_hostname=host) as tls:
                hs = time.monotonic() - t0
                tls.sendall(f"GET /api/status HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode())
                first = tls.recv(64)
                if not first.startswith(b"HTTP/1.1 200"):
                    return f"bad reply {first[:20]!r}", hs, time.monotonic() - t0
        return "ok", hs, time.monotonic() - t0
    except Exception as e:  # noqa: BLE001 - every failure is the finding
        return type(e).__name__, hs, time.monotonic() - t0


def ws_unheard(pcap_txt: str, host: str, ws_port: int) -> tuple[float, float]:
    """From tcpdump text: the longest gap between the board's acknowledgements
    of new /ws client bytes (s), and when it started (epoch)."""
    me = None
    acks: list[tuple[float, int]] = []
    sent: list[tuple[float, int]] = []
    pat = re.compile(r"^(\d+\.\d+) IP (\S+)\.(\d+) > (\S+)\.(\d+): Flags \[[^\]]+\](?:, seq \d+:(\d+))?(?:, ack (\d+))?")
    for line in pcap_txt.splitlines():
        m = pat.match(line)
        if not m:
            continue
        t, src, sport, dst, dport, seq_end, ack = m.groups()
        if dst == host and int(sport) == ws_port and seq_end:
            sent.append((float(t), int(seq_end)))
        elif src == host and int(dport) == ws_port and ack:
            acks.append((float(t), int(ack)))
    if not sent or not acks:
        return -1.0, 0.0
    # The board heard client byte X no later than its first ACK >= X, so the
    # longest gap between ACK advances bounds the longest time it heard
    # nothing. The client answers a PING per push, so the calm baseline is
    # about one push period (1 s). An upper bound: the board's ACK itself can
    # be late on the air.
    worst, at = 0.0, 0.0
    last_heard, acked_to = acks[0][0], 0
    for t, a in acks:
        if a > acked_to:
            if t - last_heard > worst:
                worst, at = t - last_heard, last_heard
            last_heard, acked_to = t, a
    return worst, at


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("host")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--storms", type=int, default=3)
    ap.add_argument("--rate", type=float, default=100.0, help="mDNS packets/s (the router's storm: 70-105)")
    ap.add_argument("--secs", type=float, default=5.0)
    ap.add_argument("--calm", type=float, default=20.0, help="seconds between storms (control handshakes)")
    ap.add_argument("--timeout", type=float, default=15.0)
    ap.add_argument("--pcap", default="")
    a = ap.parse_args(argv)
    if a.rate * a.secs > MAX_PACKETS_PER_STORM:
        print(f"storm capped at {MAX_PACKETS_PER_STORM} packets", file=sys.stderr)
    host = socket.gethostbyname(a.host)
    pcap = a.pcap or os.path.join(tempfile.mkdtemp(prefix="storm"), "storm.pcap")
    dev = re.search(r" dev (\S+)", subprocess.run(["ip", "route", "get", host], capture_output=True, text=True).stdout)
    dump = subprocess.Popen(["sudo", "-n", "tcpdump", "-i", dev.group(1) if dev else "any", "-s", "128", "-w", pcap,
                             f"host {host} and tcp port {a.port}"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    time.sleep(2)
    if dump.poll() is not None:
        print("tcpdump did not start (sudo -n?):", dump.stderr.read().decode(errors="replace"), file=sys.stderr)
        return 2
    results: list[tuple[str, float, float, float]] = []  # outcome, hs, total, wall start
    storms: list[tuple[float, float]] = []  # wall start, end of each storm
    stop = threading.Event()

    def prober() -> None:
        while not stop.is_set():
            wall = time.time()
            out, hs, tot = fresh(host, a.port, a.timeout)
            results.append((out, hs, tot, wall))
            time.sleep(0.3)

    with live_ws(host, a.port) as (opened, err):
        if not opened:
            print(f"/ws did not open {err}", file=sys.stderr)
            dump.terminate()
            return 2
        # The only connection to the board open now is the /ws.
        rows = subprocess.run(["ss", "-tnH", "state", "established", f"dst {host}:{a.port}"],
                              capture_output=True, text=True).stdout.splitlines()
        ports = [int(r.split()[-2].rsplit(":", 1)[1]) for r in rows if r.split()]
        ws_port = ports[0] if len(ports) == 1 else None
        th = threading.Thread(target=prober, daemon=True)
        th.start()
        time.sleep(a.calm / 2)
        for k in range(1, a.storms + 1):
            t = time.time()
            n = storm(a.rate, a.secs, seed=k)
            storms.append((t, time.time()))
            print(f"{time.strftime('%T', time.localtime(t))} storm {k}: {n} mDNS responses in {a.secs:.0f} s", flush=True)
            time.sleep(a.calm)
        stop.set()
        th.join(a.timeout + 5)
    time.sleep(1)
    subprocess.run(["sudo", "-n", "kill", "-INT", str(dump.pid)], check=False)
    dump.wait(10)
    txt = subprocess.run(["sudo", "-n", "tcpdump", "-r", pcap, "-nn", "-tt"], capture_output=True, text=True).stdout
    worst, at = ws_unheard(txt, host, ws_port) if ws_port else (-1.0, 0.0)

    # A connection is a storm's if it was open at any moment of one.
    def in_storm(r: tuple[str, float, float, float]) -> bool:
        return any(r[3] <= e and r[3] + r[2] >= b for b, e in storms)

    bad = 0
    for ph in ("calm", "storm"):
        rows = [r for r in results if in_storm(r) == (ph == "storm")]
        fails = [r for r in rows if r[0] != "ok"]
        hss = sorted(r[1] for r in rows if r[1] >= 0)
        p50 = hss[len(hss) // 2] if hss else -1
        print(f"{ph:5}: {len(rows)} fresh connections, {len(fails)} failed; handshake p50 {p50*1000:.0f} ms, "
              f"max {max(hss)*1000 if hss else -1:.0f} ms")
        for r in fails:
            print(f"   FAIL {time.strftime('%T', time.localtime(r[3]))} {ph}: {r[0]} after {r[2]:.2f} s")
        bad += len(fails)
    if ws_port is None:
        print("ws: could not identify the /ws socket; unheard not measured")
    else:
        print(f"ws: longest the board went without acking the /ws client: {worst:.2f} s "
              f"(from {time.strftime('%T', time.localtime(at))}); renew window {WS_HEARD_S:.0f} s, "
              f"belt held at ~{WS_HEARD_S + LEASE_S - 1:.0f}-{WS_HEARD_S + LEASE_S:.0f} s")
    print(f"pcap: {pcap}")
    red = bad > 0 or (ws_port is not None and worst > WS_HEARD_S)
    print("VERDICT:", "RED" if red else "GREEN")
    return 1 if red else 0


if __name__ == "__main__":
    sys.exit(main())
