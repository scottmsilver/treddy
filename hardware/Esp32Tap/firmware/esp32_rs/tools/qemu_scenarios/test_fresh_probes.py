"""Fresh-connection probes beside a connected app are all answered (bd 5mue).

On board 1 (dc92cbc-heap: 6198505 + the heap branch) `ship_check --nobelt`
opens one TLS connection per route probe while the app's sessions sit idle,
and 2 of 4 runs had a probe end in SSLZeroReturnError: the server sent
close_notify before any response. 893bb68 answered every probe every run. The
same log showed the reaper closing an app lane at its 30 s idle limit.

Probed exactly as ship_check does (tools/ship_check.py `check_routes`, via
appsim.Lane): a NEW keep-alive HTTPS connection per probe, GET for a GET route
and PATCH (registered nowhere, so IDF answers 405) for every other, no body.
One app is connected throughout: its /ws and its two REST lanes
(`REST_LANES`), the lanes idle long enough to reach the 30 s idle reap.

repro: env -C tools/qemu_scenarios python3 -m pytest test_fresh_probes.py -q -s
"""

from __future__ import annotations

import contextlib
import http.client
import ssl
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "qemu_harness"))
import httpc  # noqa: E402
import wsc  # noqa: E402
from conftest import *  # noqa: F401,F403,E402
from test_route_table import ROUTES  # noqa: E402
from test_socket_budget import REST_LANES, call, tls_session  # noqa: E402

#: Past reqbudget::conn::IDLE_REAP_US (30 s), so the app's idle lanes are
#: reaped while probes are in flight, as on the board.
ROUNDS = 2


def probe(s, method: str, path: str) -> tuple[int | None, str]:
    """One probe on its own new connection, as appsim.Lane makes it."""
    conn = http.client.HTTPSConnection("127.0.0.1", s.http_port, timeout=20, context=httpc.tls_context())
    try:
        conn.request(method, path)
        r = conn.getresponse()
        r.read()
        return r.status, ""
    except (ssl.SSLError, OSError, http.client.HTTPException) as e:
        return None, f"{type(e).__name__}: {e}"
    finally:
        conn.close()


def test_every_fresh_probe_is_answered_beside_an_idle_app(qemu):
    s = qemu(net=True)
    s.wait_log(r"https server up on :8000", timeout=180)
    with contextlib.ExitStack() as stack:
        ws = stack.enter_context(wsc.WsClient(s))
        assert ws.frame(timeout=20) == {"type": "connection", "connected": True}
        for _ in range(REST_LANES):
            t = tls_session(s)
            stack.callback(t.close)
            assert call(t, "GET", "/api/status")[0] == 200
        mark = s.line_count()
        t0 = time.monotonic()
        failed = []
        count = 0
        for _ in range(ROUNDS):
            for method, path in ROUTES:
                verb = method if method == "GET" else "PATCH"
                st, err = probe(s, verb, path)
                count += 1
                if st is None:
                    failed.append(f"{verb} {path}: {err}")
                ws.collect(0.05)  # keep the app's /ws drained, as the app does
        dt = time.monotonic() - t0
        log = [ln for ln in s.lines()[mark:] if "http:" in ln or "tls:" in ln]
        print(f"\n5mue: {count} probes in {dt:.0f} s, {len(failed)} unanswered; device: {log[-20:]}")
        assert not failed, f"{len(failed)}/{count} probes got no answer: {failed[:6]}; device: {log[-12:]}"
