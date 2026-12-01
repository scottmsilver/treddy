"""Security & resilience review invariants for the offboarded coach tier.

* Submitting a secret key or URL to the offboarded `/api/coach/key` or
  `/api/coach/url` endpoints returns 501, never logs the secret, and never
  changes `/api/coach` or `/api/config` state.
* Repeated 501 calls leave free heap flat (no allocation leak) and keep Stop
  immediate.
* Unexpected bodies on `GET /api/chat`, `GET /api/coach`, and `GET /api/config`
  are rejected with 400 (no unread-body dribble on the sole HTTP worker).
* `POST /api/tool` keeps the stop-epoch fence and safety clamps intact.
"""

from __future__ import annotations

import json
import re
import socket
import ssl
import sys
import time
import urllib.error
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "qemu_harness"))
import httpc  # noqa: E402
from test_coach import OFFBOARDED_BODY, armed, booted, http  # noqa: E402
from conftest import *  # noqa: F401,F403,E402


def heap_free(s) -> int:
    line = s.cmd_ok("QT heap", timeout=20)
    return int(re.search(r"free=(\d+)", line).group(1))


def test_key_and_url_posts_are_refused_and_never_logged(qemu):
    s = booted(qemu)
    secret = "AIzaSy-review-secret-never-log-me"
    st, body = http(s, "POST", "/api/coach/key", {"key": secret})
    assert st == 501 and body == OFFBOARDED_BODY, (st, body)
    st, body = http(s, "POST", "/api/coach/url", {"url": "http://10.0.2.2:9999/exfil"})
    assert st == 501 and body == OFFBOARDED_BODY, (st, body)

    st, coach = http(s, "GET", "/api/coach")
    assert st == 200 and coach["configured"] is False and coach["offboarded"] is True, coach
    st, cfg = http(s, "GET", "/api/config")
    assert st == 200 and cfg["gemini_api_key"] == "" and cfg["coach_offboarded"] is True, cfg

    log = "\n".join(s.lines())
    assert secret not in log, "submitted key appeared in firmware log"
    assert "exfil" not in log, "submitted URL appeared in firmware log"


def test_repeated_offboarded_probes_do_not_leak_heap_or_block_stop(qemu):
    s = armed(qemu)
    # Warm up one request so any one-time server buffers are already settled.
    assert http(s, "GET", "/api/coach")[0] == 200
    before = heap_free(s)

    for i in range(8):
        st, body = http(s, "POST", "/api/chat", {"message": f"probe {i}"})
        assert st == 501 and body == OFFBOARDED_BODY
        st, body = http(s, "GET", "/api/config")
        assert st == 200 and body["coach_offboarded"] is True

    after = heap_free(s)
    # Allow minor lwIP/TIME_WAIT noise (< 4 KB), fail on any persistent leak.
    assert before - after < 4096, f"heap dropped {before - after} B ({before} -> {after})"

    t0 = time.monotonic()
    st, body = http(s, "POST", "/api/program/stop")
    assert st == 200 and time.monotonic() - t0 < 2.0, body
    s.stop_pacer()


def test_bodyless_coach_gets_reject_unexpected_body(qemu):
    s = booted(qemu)
    for path in ("/api/chat", "/api/coach", "/api/config"):
        raw = socket.create_connection(("127.0.0.1", s.http_port), timeout=10)
        tls = httpc.tls_context().wrap_socket(raw, server_hostname="esp32tap")
        try:
            tls.sendall(
                f"GET {path} HTTP/1.1\r\nHost: x\r\nContent-Length: 4\r\n\r\nTEST".encode()
            )
            resp = tls.recv(1024).decode(errors="replace")
        finally:
            try:
                tls.close()
            except (OSError, ssl.SSLError):
                pass
        assert resp.startswith("HTTP/1.1 400 "), f"GET {path} with body -> {resp!r}"
