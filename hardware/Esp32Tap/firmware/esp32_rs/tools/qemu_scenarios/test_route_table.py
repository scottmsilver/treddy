"""Every route the firmware documents is actually registered.

THE FAILURE THIS CATCHES IS SILENT ON THE DEVICE. `httpd_register_uri_handler`
refuses a handler once `max_uri_handlers` slots are taken, IDF logs
`no slots left`, `main` logs `<module> register failed`, and every route that
DID fit keeps working. The device looks healthy while the missing route answers
IDF's own `404 Nothing matches the given URI`, which a client reads as much
older firmware. It happened once already: the coach tier's five routes did not
fit the 40-slot table (see the comment on `max_uri_handlers` in net/http.rs).

Two properties, one boot each:

* the boot log has no refused registration, reports how many handlers were
  registered, and leaves room for every route the Pi-parity plan still has to
  add (`PLANNED_ROUTES`). The table is sized for those up front so a Wave-1
  package cannot overflow it by registering last;
* every route in `ROUTES` answers something other than IDF's 404 (or IDF's 405
  for a method the URI does not handle). An application 404 is fine: the
  record routes answer it for an unknown id, as JSON.

ADDING A ROUTE: append it to `ROUTES` and, if it was one of the planned ones,
lower `PLANNED_ROUTES` by one. The count line is asserted to equal
`len(ROUTES)`, so a route registered without being listed here fails too.

Probes are harmless by construction: QEMU has no console traffic, so nothing
here can take the belt (the controller refuses emulate entry without a fresh
console frame), and every body is `{}`.
"""

from __future__ import annotations

import http.client
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "qemu_harness"))
import httpc  # noqa: E402
import wsc  # noqa: E402
from conftest import *  # noqa: F401,F403,E402

# (method, path to request). Wildcard templates are probed with a concrete id.
ROUTES: tuple[tuple[str, str], ...] = (
    # net/http.rs (the banner; `/ws` is probed separately, it must upgrade)
    ("GET", "/"),
    # net/api.rs
    ("GET", "/api/status"),
    ("POST", "/api/speed"),
    ("POST", "/api/incline"),
    # net/program.rs
    ("GET", "/api/program"),
    ("POST", "/api/program/load"),
    ("POST", "/api/program/start"),
    ("POST", "/api/program/stop"),
    ("POST", "/api/reset"),
    ("POST", "/api/program/pause"),
    ("POST", "/api/program/skip"),
    ("POST", "/api/program/prev"),
    ("POST", "/api/program/extend"),
    ("POST", "/api/program/adjust-duration"),
    ("POST", "/api/program/quick-start"),
    # net/records.rs
    ("GET", "/api/programs/history"),
    ("GET", "/api/workouts"),
    ("GET", "/api/runs"),
    ("POST", "/api/workouts"),
    ("POST", "/api/programs/history/route-table-probe/load"),
    ("POST", "/api/workouts/route-table-probe/load"),
    ("PUT", "/api/workouts/route-table-probe"),
    ("DELETE", "/api/workouts/route-table-probe"),
    # net/profile.rs
    ("GET", "/api/profiles"),
    ("POST", "/api/profiles"),
    ("GET", "/api/profile/active"),
    ("POST", "/api/profile/select"),
    ("POST", "/api/profile/guest"),
    ("POST", "/api/profile/guest/convert"),
    ("GET", "/api/user"),
    ("PUT", "/api/user"),
    ("PUT", "/api/profiles/route-table-probe"),
    ("POST", "/api/profiles/route-table-probe/avatar"),
    ("DELETE", "/api/profiles/route-table-probe"),
    # net/hrm.rs
    ("GET", "/api/hrm"),
    ("POST", "/api/hrm/select"),
    ("POST", "/api/hrm/forget"),
    ("POST", "/api/hrm/scan"),
    # net/coach.rs
    ("POST", "/api/chat"),
    ("GET", "/api/chat"),
    ("GET", "/api/coach"),
    ("POST", "/api/coach/key"),
    ("POST", "/api/coach/url"),
    # net/debug.rs (WP-D)
    ("POST", "/api/emulate"),
    ("POST", "/api/proxy"),
    ("GET", "/api/log"),
    ("POST", "/api/device-log"),
    ("GET", "/api/session"),
    # net/coach.rs, the voice surface (WP-F)
    ("GET", "/api/config"),
    ("POST", "/api/tool"),
    ("POST", "/api/voice/extract-intent"),
    ("POST", "/api/program/generate"),
    # net/gpx.rs
    ("POST", "/api/gpx/upload"),
    # net/backup.rs, net/ota.rs (WP-I1). Token-gated: unauthenticated probes
    # get the firmware's own 403/401, which is what this file checks for.
    ("GET", "/api/backup"),
    ("POST", "/api/restore"),
    ("GET", "/api/ota"),
    ("POST", "/api/ota"),
)
# `/ws`, registered in net/http.rs next to the banner.
WS_ROUTES = 1

# Routes the Pi-parity plan (v2, section 5) still adds: WP-E 0-1 (counted as
# 1). Every other package's routes are listed above: WP-B's GET /api/session is
# the one WP-D registers in net/debug.rs, and WP-I1 registered 4 for its
# planned 3 (`GET /api/ota` reports the build id the update tool polls for).
# The table must already have room for all of them.
PLANNED_ROUTES = 1

# IDF's own answers (esp_http_server, httpd_txrx.c `httpd_resp_send_err`).
IDF_404 = "Nothing matches the given URI"
IDF_405 = "Specified method is invalid for this resource"

# net/http.rs logs this once every module has registered. Keep in step.
COUNT_LINE = re.compile(r"http: (\d+) uri handlers registered, table holds (\d+)")


def boot(qemu):
    s = qemu(net=True)
    s.wait_log(r"https server up on :8000", timeout=180)
    return s


def probe(sess, method: str, path: str) -> tuple[int, str]:
    """One request on its own TLS connection. Returns (status, body text)."""
    conn = http.client.HTTPSConnection(
        "127.0.0.1", sess.http_port, timeout=20, context=httpc.tls_context()
    )
    try:
        body = b"{}" if method in ("POST", "PUT") else None
        headers = {"Connection": "close"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=body, headers=headers)
        r = conn.getresponse()
        return r.status, r.read().decode(errors="replace")
    finally:
        conn.close()


def test_boot_log_has_no_refused_route_and_room_for_the_plan(qemu):
    s = boot(qemu)
    log = "\n".join(s.lines())
    problems = []
    for bad in ("no slots left", "register failed"):
        hits = [ln.strip() for ln in log.splitlines() if bad in ln]
        if hits:
            problems.append(f"boot log has {bad!r}: {hits}")
    m = COUNT_LINE.search(log)
    if m is None:
        problems.append(
            "boot log has no handler-count line "
            f"({COUNT_LINE.pattern!r}); the table's headroom is unproven"
        )
    else:
        registered, capacity = int(m.group(1)), int(m.group(2))
        expected = len(ROUTES) + WS_ROUTES
        if registered != expected:
            problems.append(
                f"{registered} handlers registered, but this file lists {expected}: "
                "a route was added or lost without updating ROUTES"
            )
        if registered + PLANNED_ROUTES > capacity:
            problems.append(
                f"table holds {capacity}: {registered} registered + {PLANNED_ROUTES} "
                f"planned = {registered + PLANNED_ROUTES} would overflow it"
            )
    assert not problems, "\n  ".join(["route table:"] + problems)


def test_every_documented_route_answers(qemu):
    s = boot(qemu)
    missing = []
    for method, path in ROUTES:
        status, text = probe(s, method, path)
        if (status == 404 and IDF_404 in text) or (status == 405 and IDF_405 in text):
            missing.append(f"{method} {path} -> {status} {text.strip()[:60]!r}")
    with wsc.WsClient(s):
        pass  # __enter__ asserts the 101 upgrade
    assert not missing, "routes answered by IDF, not by the firmware:\n  " + "\n  ".join(missing)
