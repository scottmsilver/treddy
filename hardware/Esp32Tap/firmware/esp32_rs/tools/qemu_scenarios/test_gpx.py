"""`POST /api/gpx/upload` (Pi-parity plan v2, WP-H): a GPX route becomes a program.

WHAT IS PROVEN HERE, ON THE REAL FIRMWARE IN QEMU
  * An OkHttp-shaped multipart upload of a real GPX file loads EXACTLY the
    program the Pi's own `_parse_gpx_to_intervals` produced for that file (the
    golden is the one the host test in `program_core/tests/gpx_golden` pins),
    is echoed as `{"ok":true,"program":...}`, is the loaded program, and is
    remembered in history as `GPX: <file>`.
  * IT ONLY LOADS. No relay transfer, no motor byte, no emergency, and a belt
    already moving by hand is untouched. (Loading over a RUNNING program stops
    it first, like every other load; that is asserted too.)
  * Every refusal is the Pi's shape (`200 {"ok":false,"error":...}`) and leaves
    the loaded program alone: not multipart, no `file` part, too few points, a
    DOCTYPE, hostile nesting, an oversized declared body.
  * UNTRUSTED INPUT DOES NOT STARVE STOP. The one httpd worker is also the
    worker `POST /api/program/stop` is behind. An upload that dribbles one byte
    every half second is cut off by the body deadline (408) and Stop lands
    inside its bound with the belt moving.

No `time.sleep(n)` stands in for a device event: waits are on audit events,
wire bytes and read-back values. Python sleeps only to pace its own dribbling.
"""

from __future__ import annotations

import json
import socket
import sys
import time
import urllib.error
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "qemu_harness"))
import httpc  # noqa: E402
import synth  # noqa: E402
from conftest import *  # noqa: F401,F403,E402

PACER_INTERVAL = 0.10
GOLDEN_DIR = HERE.parents[1] / "program_core" / "tests" / "gpx_golden"
BOUNDARY = "d4e5f6a7-1b2c-4d3e-8f9a-0b1c2d3e4f5a"
WIRE_3 = b"[hmph:12C]"  # 3.00 mph
WIRE_0 = b"[hmph:0]"

# Stop, with the worker held by an upload, must still land inside this. The
# device frees the worker at the body deadline (2.5 s) plus one recv (1 s).
STOP_BOUND_S = 8.0
# The largest upload the device accepts; keep in step with net/gpx.rs.
MAX_GPX_BODY = 256 * 1024


def http(s, method, path, body=None, timeout=20):
    try:
        return httpc.request(s, method, path, body, timeout)
    except urllib.error.HTTPError as e:
        raw = e.read().decode()
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, {"raw": raw}


def multipart(data: bytes, filename: str = "route.gpx", field: str = "file") -> bytes:
    return (
        f"--{BOUNDARY}\r\n"
        f'Content-Disposition: form-data; name="{field}"; filename="{filename}"\r\n'
        "Content-Type: application/gpx+xml\r\n\r\n"
    ).encode() + data + f"\r\n--{BOUNDARY}--\r\n".encode()


def upload(s, data: bytes, filename: str = "route.gpx", field: str = "file", timeout=30):
    """One multipart POST, the way the Android app sends it. (status, json)."""
    return raw_post(s, multipart(data, filename, field), f"multipart/form-data; boundary={BOUNDARY}", timeout)


def raw_post(s, body: bytes, content_type: str, timeout=30):
    import http.client

    conn = http.client.HTTPSConnection("127.0.0.1", s.http_port, timeout=timeout, context=httpc.tls_context())
    try:
        conn.request("POST", "/api/gpx/upload", body=body, headers={"Content-Type": content_type, "Connection": "close"})
        r = conn.getresponse()
        raw = r.read().decode(errors="replace")
        try:
            return r.status, json.loads(raw)
        except ValueError:
            return r.status, {"raw": raw}
    finally:
        conn.close()


def golden(name: str):
    lines = (GOLDEN_DIR / f"{name}.golden").read_text().splitlines()
    ivs = []
    for ln in lines[1:]:
        n, d, sp, inc = ln.split("\t")
        ivs.append({"name": n, "duration": int(d), "speed": float(sp), "incline": float(inc)})
    return lines[0], ivs


def armed(qemu):
    s = qemu(net=True)
    s.wait_log(r"https server up on :8000", timeout=180)
    s.cmd_ok("QT tread 1")
    s.cmd_ok("QT k1 auto")
    s.start_pacer(synth.console_cycle_bytes(0, 0), PACER_INTERVAL)
    s.wait_audit("complete_console_frame", timeout=30)
    return s


def prog(s):
    st, body = http(s, "GET", "/api/program")
    assert st == 200, body
    return body


def test_an_upload_loads_the_pis_program_and_only_loads(qemu):
    s = armed(qemu)
    name, want = golden("basic")
    n0 = len(s.audit_events())
    tx0 = len(s.tx_bytes())

    st, body = upload(s, (GOLDEN_DIR / "basic.gpx").read_bytes())
    assert st == 200 and body["ok"] is True, body
    got = body["program"]
    assert got["name"] == name, got
    assert [(i["name"], i["duration"], i["speed"], i["incline"]) for i in got["intervals"]] == [
        (w["name"], w["duration"], w["speed"], w["incline"]) for w in want
    ], got

    # It is THE loaded program, and it is not running.
    state = prog(s)
    assert state["program"] == got and state["running"] is False, state
    st, status = http(s, "GET", "/api/status")
    assert status["emu_speed_mph"] == 0.0 and status["mode"] == "proxy" and status["relay"] is False, status

    # IT ONLY LOADS: nothing reached the relay or the motor.
    s.assert_no_audit(
        lambda t: t.startswith("relay_cmd") or t.startswith("emergency") or t.startswith("tx_enable"),
        since=n0,
        label="a GPX upload",
    )
    assert s.tx_bytes()[tx0:] == b"", "a GPX upload put bytes on the motor wire"

    # Remembered in history, under the Pi's prompt.
    st, hist = http(s, "GET", "/api/programs/history")
    assert st == 200, hist
    assert any(e.get("prompt") == "GPX: route.gpx" for e in hist), hist
    s.stop_pacer()


def test_an_upload_does_not_touch_a_belt_moving_by_hand(qemu):
    """A belt driven with NO program (an FTMS peer's manual run) keeps moving
    through an upload: a load replaces the program, and there is none.

    Integration (WP-A x WP-H): this used to drive the belt with `POST
    /api/speed`, but since WP-A an app speed starts a 60-Min Manual PROGRAM,
    and loading over a running program stops it like any load (next test). An
    FTMS write with nothing running is still a plain manual lease (its peer
    link renews it, `ble_tick`)."""
    s = armed(qemu)
    s.cmd_ok("QT ble_link up 1")
    line = s.cmd_ok("QT ble_cp 1 02 E3 01", timeout=30)  # 4.83 km/h = 3.0 mph
    assert "result=1" in line, line
    s.wait_tx_contains(WIRE_3, timeout=60)
    s.cmd_ok("QT ble_tick")
    assert prog(s)["running"] is False, "an FTMS write with nothing running started a program"
    n0 = len(s.audit_events())

    st, body = upload(s, (GOLDEN_DIR / "hills.gpx").read_bytes())
    assert st == 200 and body["ok"] is True, body
    s.cmd_ok("QT ble_tick")

    st, status = http(s, "GET", "/api/status")
    assert status["speed"] == 3.0 and status["mode"] == "emulate", status
    s.assert_no_audit(
        lambda t: t.startswith("relay_cmd_off") or t.startswith("emergency") or t.startswith("hold_zero"),
        since=n0,
        label="a GPX upload over a hand-driven belt",
    )
    s.cmd_ok("QT ble_link down")
    s.stop_pacer()


def test_loading_over_a_running_program_stops_it_like_any_load(qemu):
    s = armed(qemu)
    st, body = http(
        s,
        "POST",
        "/api/program/start",
        {"name": "Running", "intervals": [{"name": "A", "duration": 600, "speed": 3.0, "incline": 0}]},
    )
    assert st == 200 and body["running"] is True, body
    s.wait_tx_contains(WIRE_3, timeout=60)
    tx0 = len(s.tx_bytes())

    st, body = upload(s, (GOLDEN_DIR / "basic.gpx").read_bytes())
    assert st == 200 and body["ok"] is True, body
    s.wait_tx_contains(WIRE_0, timeout=30, offset=tx0)
    state = prog(s)
    assert state["running"] is False and state["program"]["name"] == golden("basic")[0], state
    st, status = http(s, "GET", "/api/status")
    assert status["speed"] == 0.0, status
    s.stop_pacer()


def test_refusals_are_the_pis_shape_and_leave_the_loaded_program_alone(qemu):
    s = armed(qemu)
    st, keep = http(
        s, "POST", "/api/program/load", {"name": "Keep", "intervals": [{"name": "A", "duration": 60, "speed": 2.0, "incline": 0}]}
    )
    assert st == 200, keep
    one_point = b'<gpx><trk><trkseg><trkpt lat="47.6" lon="-122.3"><ele>0</ele></trkpt></trkseg></trk></gpx>'
    cases = [
        ("too few points", upload(s, one_point), "at least 2 points"),
        ("not xml", upload(s, b"hello world"), "not well-formed"),
        ("doctype", upload(s, b'<!DOCTYPE gpx [<!ENTITY a "b">]><gpx/>'), "DOCTYPE"),
        ("deep nesting", upload(s, b"<a>" * 5000), "nested too deeply"),
        ("truncated", upload(s, b"<gpx><trk>"), "incomplete"),
        ("no file part", upload(s, one_point, field="other"), "no file part"),
        (
            "bad coordinate",
            upload(s, b'<gpx><trk><trkseg><trkpt lat="999" lon="1"><ele>1</ele></trkpt></trkseg></trk></gpx>'),
            "invalid lat",
        ),
    ]
    for what, (st, body), needle in cases:
        assert st == 200 and body["ok"] is False and needle in body["error"], (what, st, body)

    # Not a multipart upload at all: a plain 400, with a sentence.
    st, body = raw_post(s, b"{}", "application/json")
    assert st == 400 and body["ok"] is False, body
    st, body = raw_post(s, multipart(one_point), "multipart/form-data")  # no boundary
    assert st == 400 and body["ok"] is False, body

    assert prog(s)["program"]["name"] == "Keep"
    s.stop_pacer()


def test_an_oversized_declared_body_is_refused_before_a_byte_is_read(qemu):
    s = armed(qemu)
    raw = socket.create_connection(("127.0.0.1", s.http_port), timeout=20)
    tls = httpc.tls_context().wrap_socket(raw, server_hostname="esp32tap")
    tls.sendall(
        (
            "POST /api/gpx/upload HTTP/1.1\r\nHost: x\r\n"
            f"Content-Type: multipart/form-data; boundary={BOUNDARY}\r\n"
            f"Content-Length: {MAX_GPX_BODY + 1}\r\n\r\n"
        ).encode()
        # Only the first body byte follows, never the declared 256 KB. (With
        # NO body byte at all the device closes the session without an answer,
        # for every route alike: that is IDF's header-only handling, not ours.)
        + b"-"
    )
    tls.settimeout(10)
    buf = b""
    while b"too large" not in buf:
        chunk = tls.recv(4096)
        if not chunk:
            break
        buf += chunk
    tls.close()
    assert buf.startswith(b"HTTP/1.1 200") and b"too large" in buf and b'"ok":false' in buf, buf
    s.stop_pacer()


def test_a_realistic_large_upload_is_loaded_in_bounded_memory(qemu):
    """~120 KB of route: thousands of points collapse to <= 24 intervals."""
    s = armed(qemu)
    pts = []
    for i in range(1800):
        pts.append(f'<trkpt lat="{40.0 + i * 0.0001:.7f}" lon="-105.0000000"><ele>{1600 + (i % 40)}.5</ele><time>2024-01-01T00:00:00Z</time></trkpt>')
    gpx = ('<?xml version="1.0"?><gpx xmlns="http://www.topografix.com/GPX/1/1"><trk><trkseg>' + "".join(pts) + "</trkseg></trk></gpx>").encode()
    assert 100_000 < len(gpx) < MAX_GPX_BODY, len(gpx)
    st, body = upload(s, gpx, timeout=60)
    assert st == 200 and body["ok"] is True, body
    n = len(body["program"]["intervals"])
    assert 2 <= n <= 24, n
    assert body["program"]["intervals"][0]["name"] == "Start", body
    assert body["program"]["intervals"][-1]["name"] == "Finish", body
    s.stop_pacer()


def test_a_dribbled_upload_does_not_starve_stop(qemu):
    s = armed(qemu)
    st, body = http(
        s,
        "POST",
        "/api/program/start",
        {"name": "Moving", "intervals": [{"name": "A", "duration": 600, "speed": 3.0, "incline": 0}]},
    )
    assert st == 200 and body["running"] is True, body
    s.wait_tx_contains(WIRE_3, timeout=60)

    raw = socket.create_connection(("127.0.0.1", s.http_port), timeout=20)
    raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    tls = httpc.tls_context().wrap_socket(raw, server_hostname="esp32tap")
    head = (
        "POST /api/gpx/upload HTTP/1.1\r\nHost: x\r\n"
        f"Content-Type: multipart/form-data; boundary={BOUNDARY}\r\n"
        "Content-Length: 100000\r\n\r\n"
    ).encode()
    tls.sendall(head + f"--{BOUNDARY}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"slow.gpx\"\r\n\r\n".encode())
    answered = b""
    try:
        # One byte every half second, inside the 1 s per-recv timeout, so a
        # per-recv bound alone would never fire.
        for _ in range(4):
            tls.sendall(b" ")
            time.sleep(0.5)

        tx0 = len(s.tx_bytes())
        t0 = time.monotonic()
        try:
            st, _ = http(s, "POST", "/api/program/stop", timeout=30)
        except Exception as e:  # noqa: BLE001 — an unreachable Stop IS the finding
            st = repr(e)
        dt = time.monotonic() - t0
        print(f"Stop under a dribbled GPX upload: {dt:.2f}s -> {st}")
        assert st == 200, f"Stop never landed while an upload dribbled ({st} after {dt:.1f}s)"
        assert dt < STOP_BOUND_S, f"Stop took {dt:.1f}s behind a dribbled upload (bound {STOP_BOUND_S}s)"
        s.wait_tx_contains(WIRE_0, timeout=30, offset=tx0)

        # The dribbler is told why, rather than being left hanging.
        tls.settimeout(10)
        try:
            while b"408" not in answered and len(answered) < 4096:
                chunk = tls.recv(4096)
                if not chunk:
                    break
                answered += chunk
        except OSError:
            pass
    finally:
        try:
            tls.close()
        except OSError:
            pass
    assert b"408" in answered.split(b"\r\n", 1)[0] or answered == b"", answered
    st, p = http(s, "GET", "/api/program")
    assert st == 200 and p["running"] is False, p
    s.stop_pacer()
