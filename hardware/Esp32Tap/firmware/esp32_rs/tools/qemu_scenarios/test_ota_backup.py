"""Over-the-air update and backup (Pi-parity WP-I1: net/ota.rs, net/backup.rs).

What has to be true, each shown on a real guest:

* every update and backup route refuses a request without the device's token,
  before reading its body, and a device with no token refuses everything;
* nothing is written while the belt moves: `begin` is refused, an upload in
  flight is DROPPED by the next chunk, and backup and restore are refused;
* an uploaded image is verified, booted, CONFIRMED, and reported by its build
  id (the ELF SHA-256 in its app descriptor) — driven end to end by the real
  tool, hardware/Esp32Tap/tools/ota_deploy.py, backup step included;
* an image that boots but never confirms is ROLLED BACK by the bootloader on
  the next reset (CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE);
* a backup restores onto the device it came from, idempotently.

The "new" image is the running test image with one byte of its ELF SHA-256
changed and its checksum and digest recomputed: a different build id, the same
code. Building a second firmware for the test would cost minutes and prove
nothing more about the update path.

The rollback case uses `QT ota_noconfirm` to make the next boot skip
`confirm_boot`; everything else (otadata, PENDING_VERIFY, the bootloader's
ABORTED decision, the fall back to `factory`) is the real IDF path.

repro: env -C tools/qemu_scenarios python3 -m pytest test_ota_backup.py -q -n 4
"""

from __future__ import annotations

import hashlib
import http.client
import json
import re
import secrets
import socket
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "qemu_harness"))
sys.path.insert(0, str(HERE.parents[3] / "tools"))  # hardware/Esp32Tap/tools
import ota_deploy  # noqa: E402
import synth  # noqa: E402
import wsc  # noqa: E402
from conftest import *  # noqa: F401,F403,E402

BOOT_BANNER = r"esp32tap phase-1 safety core started"
SERVER_UP = r"https server up on :8000"
PACER_INTERVAL = 0.10
WIRE_3 = b"[hmph:12C]"  # 3.00 mph on the motor line


def booted(qemu, armed: bool = False):
    s = qemu(net=True)
    s.wait_log(SERVER_UP, timeout=240)
    if armed:
        s.cmd_ok("QT tread 1")
        s.cmd_ok("QT k1 auto")
        s.start_pacer(synth.console_cycle_bytes(0, 0), PACER_INTERVAL)
        s.wait_audit("complete_console_frame", timeout=30)
    return s


def provision(s) -> str:
    token = secrets.token_hex(32)
    s.cmd_ok(f"QT ota_token {token}")
    return token


def device(s, token: str) -> ota_deploy.Device:
    return ota_deploy.Device("127.0.0.1", s.http_port, token, pins=None)


def restarted(s, mark: int) -> None:
    s.wait_log(BOOT_BANNER, timeout=180, since_line=mark)
    s.wait_log(SERVER_UP, timeout=240, since_line=mark)


def raw(s, method: str, path: str, headers: dict | None = None, body: bytes = b"") -> tuple[int, dict]:
    conn = http.client.HTTPSConnection("127.0.0.1", s.http_port, timeout=20, context=ota_deploy.tls_context())
    try:
        conn.request(method, path, body=body or None, headers={"Connection": "close", **(headers or {})})
        r = conn.getresponse()
        text = r.read().decode(errors="replace")
        try:
            return r.status, json.loads(text)
        except ValueError:
            return r.status, {"raw": text}
    finally:
        conn.close()


def running_image(bundle: Path) -> bytes:
    return (bundle / "esp32tap.bin").read_bytes()


def with_new_build_id(image: bytes) -> bytes:
    """The same image under a different build id, still a valid image."""
    d = bytearray(image)
    at = ota_deploy.checksum_offset(bytes(d))
    assert ota_deploy.image_checksum(bytes(d)) == d[at], "checksum walk disagrees with the image"
    i = ota_deploy.ELF_SHA_OFFSET
    old = d[i]
    d[i] ^= 0x5A
    d[at] ^= old ^ d[i]
    if d[23] == 1:
        d[at + 1 : at + 33] = hashlib.sha256(bytes(d[: at + 1])).digest()
    out = bytes(d)
    ota_deploy.parse_image(out)  # verifies checksum and digest as the tool does
    return out


ROUTES = (
    ("GET", "/api/ota"),
    ("POST", "/api/ota?op=begin&size=1000000"),
    ("POST", "/api/ota?op=commit"),
    ("GET", "/api/backup"),
    ("POST", "/api/restore?set=workouts"),
)


def test_every_route_refuses_without_the_token(qemu):
    s = booted(qemu)

    # Nothing provisioned: every route refuses, whatever is presented.
    for method, path in ROUTES:
        st, body = raw(s, method, path, {"Authorization": "Bearer " + "0" * 64})
        assert st == 403, (method, path, st, body)

    token = provision(s)
    wrong = secrets.token_hex(32)
    for method, path in ROUTES:
        for hdr in ({}, {"Authorization": f"Bearer {wrong}"}, {"Authorization": f"Bearer {token[:-1]}"},
                    {"Authorization": f"bearer {token}"}, {"Authorization": token}):
            st, body = raw(s, method, path, hdr)
            assert st == 401, (method, path, hdr.keys(), st, body)
    st, body = raw(s, "GET", "/api/ota", {"Authorization": f"Bearer {token}"})
    assert st == 200 and body["ok"] and body["running"] == "factory", body

    # A refused request does not read its body: a chunk that DECLARES 8 KB and
    # sends one byte is answered at once, not after the body deadline. (One
    # byte, because IDF's parser itself calls a handler only once the first
    # body byte has arrived.)
    sock = socket.create_connection(("127.0.0.1", s.http_port), timeout=20)
    tls = ota_deploy.tls_context().wrap_socket(sock, server_hostname="esp32tap")
    t0 = time.monotonic()
    tls.sendall(b"POST /api/ota?op=chunk&offset=0 HTTP/1.1\r\nHost: x\r\nContent-Length: 8192\r\n\r\n\xe9")
    head = tls.recv(64)
    tls.close()
    assert head.startswith(b"HTTP/1.1 401"), head
    assert time.monotonic() - t0 < 2.0, "the refusal waited for the body"

    # The token survives a reset: the next boot reads it back from the token
    # partition through the production path.
    mark = s.line_count()
    s.cmd("QT reboot")
    restarted(s, mark)
    st, body = raw(s, "GET", "/api/ota", {"Authorization": f"Bearer {token}"})
    assert st == 200, body
    s.wait_log(r"ota: update token provisioned", timeout=10, since_line=mark)
    assert token not in "\n".join(s.lines()[mark:]), "the token reached the console"

    # The tier holds nothing between requests: the token partition is brought
    # up and taken down per read, a refusal allocates nothing, and a backup
    # streams through one budget slot. Free heap across a burst stays put.
    def free() -> int:
        s.wait_guest_uptime_delta(1)
        return int(re.search(r"free=(\d+)", s.cmd_ok("QT heap", timeout=20)).group(1))

    ok = {"Authorization": f"Bearer {token}"}
    for _ in range(2):
        raw(s, "GET", "/api/ota", ok)
        raw(s, "GET", "/api/backup", ok)
    before = free()
    for _ in range(10):
        assert raw(s, "GET", "/api/ota", ok)[0] == 200
        assert raw(s, "GET", "/api/backup", ok)[0] == 200
        assert raw(s, "GET", "/api/ota", {"Authorization": f"Bearer {wrong}"})[0] == 401
    after = free()
    print(f"\nheap free before={before} after={after} delta={before - after}")
    assert before - after < 1024, f"the update tier kept {before - after} bytes across 30 requests"


def drain(ws, seconds: float) -> None:
    """Discard frames for `seconds`; the client's reader answers the device's
    PINGs meanwhile, as the app's does."""
    ws.pump(seconds)


def program(name, speed=2.0):
    return {"name": name, "intervals": [{"name": "Seg 1", "duration": 600, "speed": speed, "incline": 0}]}


def test_belt_refusals_then_backup_restore_round_trip(qemu, _verified_test_bundle):
    s = booted(qemu, armed=True)
    dev = device(s, provision(s))
    image = running_image(_verified_test_bundle)

    # An upload started while idle...
    st, body = dev.json("POST", f"/api/ota?op=begin&size={len(image)}")
    assert st == 200, body
    st, body = dev.json("POST", "/api/ota?op=chunk&offset=0", image[:2048])
    assert st == 200 and body["received"] == 2048, body

    with wsc.WsClient(s) as ws:
        assert ws.frame(timeout=20) == {"type": "connection", "connected": True}
        st, body = dev.json("POST", "/api/speed", json.dumps({"value": 3.0}).encode(), auth=False)
        assert st == 200, body
        s.wait_tx_contains(WIRE_3, timeout=60)

        # ...is dropped by the first chunk that arrives with the belt moving.
        st, body = dev.json("POST", "/api/ota?op=chunk&offset=2048", image[2048:4096])
        assert st == 409 and "moving" in body["error"], body
        st, body = dev.json("GET", "/api/ota")
        assert st == 200 and body["state"] == "idle", body
        st, body = dev.json("POST", f"/api/ota?op=begin&size={len(image)}")
        assert st == 409 and "moving" in body["error"], body
        st, body = dev.json("POST", "/api/ota?op=commit")
        assert st == 409, body
        st, body = dev.json("GET", "/api/backup")
        assert st == 409, body
        st, body = dev.json("POST", "/api/restore?set=runs", b"\x03" * 40)
        assert st == 409, body
        assert ota_deploy.belt_state(dev), "the tool did not see the moving belt"

        # Let the session recorder make a run (it records past 5 s), then stop.
        t0 = s.state()["t_us"]
        while s.state()["t_us"] - t0 < 8_000_000:
            drain(ws, 0.3)
        st, body = dev.json("POST", "/api/program/stop", auth=False)
        assert st == 200, body
    s.stop_pacer()

    # Records to back up: two history entries, both saved as workouts, one run.
    for name, speed in (("Backup A", 2.0), ("Backup B", 3.5)):
        st, body = dev.json("POST", "/api/program/load", json.dumps(program(name, speed)).encode(), auth=False)
        assert st == 200, body
    st, hist = dev.json("GET", "/api/programs/history", auth=False)
    for e in hist:
        st, body = dev.json("POST", "/api/workouts", json.dumps({"history_id": e["id"]}).encode(), auth=False)
        assert st == 200, body
    deadline = time.monotonic() + 30
    while True:
        st, runs = dev.json("GET", "/api/runs", auth=False)
        if runs and runs[0].get("end_reason") != "in_progress":
            break
        assert time.monotonic() < deadline, f"the run was never finalised: {runs}"
        time.sleep(0.5)

    def snapshot():
        _, w = dev.json("GET", "/api/workouts", auth=False)
        _, r = dev.json("GET", "/api/runs", auth=False)
        _, h = dev.json("GET", "/api/programs/history", auth=False)
        return (
            [(x["name"], x["program"]["intervals"]) for x in w],
            [(x["program_name"], x["elapsed"], x["distance"], x["end_reason"]) for x in r],
            [(x["program"]["name"], x["program"]["intervals"]) for x in h],
        )

    before = snapshot()
    assert len(before[0]) == 2 and len(before[1]) == 1 and len(before[2]) == 2, before

    doc = ota_deploy.take_backup(dev, Path(f"/tmp/esp32tap-backup-{s.name}.json"))
    assert len(doc["history"]) == 2 and len(doc["workouts"]) == 2 and len(doc["runs"]) == 1, doc
    assert len(doc["build"]) == 64, doc["build"]

    # Lose the workouts, restore, and get the same records back in the same order.
    _, workouts = dev.json("GET", "/api/workouts", auth=False)
    for w in workouts:
        st, body = dev.json("DELETE", f"/api/workouts/{w['id']}", auth=False)
        assert st == 200, body
    assert snapshot()[0] == []
    counts = ota_deploy.restore(dev, doc)
    assert snapshot() == before, (counts, snapshot(), before)

    # Idempotent: a second restore adds nothing.
    ota_deploy.restore(dev, doc)
    assert snapshot() == before

    # A record this firmware did not write is refused, not stored.
    st, body = dev.json("POST", "/api/restore?set=workouts", b"\x01" + b"\xff" * 30)
    assert st == 422, body
    rec = bytes.fromhex(doc["workouts"][0])
    i = rec.index(b"Backup")
    st, body = dev.json("POST", "/api/restore?set=workouts", rec[:i] + b'"' + rec[i + 1 :])
    assert st == 422, body
    # Not UTF-8: the check must see every byte, not the valid prefix a
    # FixedStr shows (codex review).
    st, body = dev.json("POST", "/api/restore?set=workouts", rec[:i] + b"\xff" + rec[i + 1 :])
    assert st == 422, body
    assert snapshot() == before


def test_restore_puts_each_record_back_into_its_own_profile_and_refuses_a_full_set(qemu):
    """Owner decision (bd o6w4): a backup is the whole device, and restore puts
    each record back into the profile it belongs to, whichever is active when
    it is posted (a record of a profile this device does not have lands in the
    active one). A full saved-workout set of THAT profile refuses it with the
    save path's readable sentence instead of a 507."""
    s = booted(qemu)
    dev = device(s, provision(s))

    def j(method, path, body=None):
        return dev.json(method, path, json.dumps(body).encode() if body is not None else None, auth=False)

    def select(pid):
        assert j("POST", "/api/profile/select", {"id": pid})[1]["ok"] is True

    def names(pid):
        select(pid)
        st, ws = j("GET", "/api/workouts")
        st, hist = j("GET", "/api/programs/history")
        st, runs = j("GET", "/api/runs")
        return (sorted(w["program"]["name"] for w in ws), [h["program"]["name"] for h in hist], len(runs))

    st, other = j("POST", "/api/profiles", {"name": "Other"})
    assert st == 200 and other["id"] == "p1", other
    select("p1")
    for name in ("Theirs", "Spare"):
        assert j("POST", "/api/workouts", {"program": program(name), "source": "manual"})[1]["ok"] is True
    assert j("POST", "/api/program/load", program("Their History"))[0] == 200
    assert "wrote=1" in s.cmd_ok("QT run_fill 1")
    doc = ota_deploy.take_backup(dev, Path(f"/tmp/esp32tap-backup-{s.name}-profiles.json"))
    assert len(doc["workouts"]) == 2 and len(doc["history"]) == 1 and len(doc["runs"]) == 1, doc

    def drop_workout(name):
        _, ws = j("GET", "/api/workouts")
        wid = next(w["id"] for w in ws if w["program"]["name"] == name)
        assert j("DELETE", f"/api/workouts/{wid}")[1]["ok"] is True

    # Lose p1's workouts (history and runs have no delete), then restore the
    # whole backup with the OTHER profile active: the workouts go back to p1,
    # p1's history entry is rewritten in place there (add_history's same-name
    # replace), and its run is found there, already present.
    drop_workout("Theirs")
    drop_workout("Spare")
    select("local")
    counts = ota_deploy.restore(dev, doc)
    assert counts.get("added") == 3 and counts.get("present") == 1, counts
    assert names("local") == ([], [], 0), "restored into the active profile instead of the record's own"
    assert names("p1") == (["Spare", "Theirs"], ["Their History"], 1), names("p1")

    # p1 full (Theirs + 19 = 20), then restoring p1's Spare is refused.
    drop_workout("Spare")
    for i in range(19):
        st, body = j("POST", "/api/workouts", {"program": program(f"F{i:02d}"), "source": "manual"})
        assert st == 200 and body["ok"] is True, (i, body)
    st, body = j("POST", "/api/workouts", {"program": program("One Too Many"), "source": "manual"})
    assert body["ok"] is False, body
    full = body["error"]
    select("local")
    spare = next(bytes.fromhex(x) for x in doc["workouts"] if b"Spare" in bytes.fromhex(x))
    st, body = dev.json("POST", "/api/restore?set=workouts", spare)
    assert st == 200 and body["ok"] is False and body["error"] == full, (st, body)


def test_a_backup_is_the_whole_device_every_profiles_runs_included(qemu):
    """Owner decision (integration of WP-I1 x WP-E): a backup holds every
    profile's records, runs included, not only the active profile's runs."""
    s = booted(qemu)
    dev = device(s, provision(s))

    def j(method, path, body=None):
        return dev.json(method, path, json.dumps(body).encode() if body is not None else None, auth=False)

    st, other = j("POST", "/api/profiles", {"name": "Other"})
    assert st == 200 and other["id"] == "p1", other
    assert j("POST", "/api/profile/select", {"id": "p1"})[1]["ok"] is True
    assert "wrote=1" in s.cmd_ok("QT run_fill 1")
    assert j("POST", "/api/profile/select", {"id": "local"})[1]["ok"] is True
    assert "wrote=2" in s.cmd_ok("QT run_fill 2")
    doc = ota_deploy.take_backup(dev, Path(f"/tmp/esp32tap-backup-{s.name}-whole.json"))
    assert len(doc["runs"]) == 3, f"a backup must hold every profile's runs: {len(doc['runs'])}"


def test_an_image_applies_and_the_build_id_changes(qemu, _verified_test_bundle, tmp_path):
    s = booted(qemu)
    dev = device(s, provision(s))
    old = dev.json("GET", "/api/ota")[1]["build"]
    image = ota_deploy.parse_image(with_new_build_id(running_image(_verified_test_bundle)))
    assert image.build != old

    mark = s.line_count()
    # The whole tool, as an operator runs it: belt check, backup, upload,
    # commit, and the poll for the new build id.
    after = ota_deploy.deploy(dev, image, backup_dir=tmp_path, allow_test_image=True)
    assert after["build"] == image.build and after["confirmed"] is True, after
    assert after["running"] == "ota_0" and after["state"] == "idle", after
    assert list(tmp_path.glob("esp32tap-*.json")), "the tool did not take its backup first"
    s.wait_log(r"ota: image in ota_0 confirmed", timeout=10, since_line=mark)


def test_an_image_that_never_confirms_is_rolled_back(qemu, _verified_test_bundle):
    s = booted(qemu)
    dev = device(s, provision(s))
    old = dev.json("GET", "/api/ota")[1]["build"]
    image = ota_deploy.parse_image(with_new_build_id(running_image(_verified_test_bundle)))

    s.cmd_ok("QT ota_noconfirm")
    mark = s.line_count()
    body = ota_deploy.upload(dev, image, progress=lambda _m: None)
    assert body["restarting"] is True and body["build"] == image.build, body
    dev.close()
    restarted(s, mark)
    s.wait_log(r"ota: boot left unconfirmed", timeout=10, since_line=mark)
    st, body = dev.json("GET", "/api/ota")
    assert st == 200 and body["build"] == image.build and body["confirmed"] is False, body
    assert body["running"] == "ota_0", body

    # A reset before confirmation: the bootloader marks ota_0 ABORTED and boots
    # the previous image.
    mark = s.line_count()
    s.cmd("QT reboot")
    restarted(s, mark)
    dev.close()
    st, body = dev.json("GET", "/api/ota")
    assert st == 200, body
    assert body["build"] == old and body["running"] == "factory", body
    assert body["rolled_back"] == "ota_0", body
    s.wait_log(r"ota: the image in ota_0 was rolled back", timeout=10, since_line=mark)

    # ota_0 still holds that whole image. An upload of only its first 64 KB
    # must not verify against the stale bytes after it (codex review): the
    # verified image has to lie entirely inside what was uploaded.
    head = image.data[: 64 * 1024]
    st, body = dev.json("POST", f"/api/ota?op=begin&size={len(head)}")
    assert st == 200 and body["slot"] == "ota_0", body
    step = body["chunk_max"]
    for off in range(0, len(head), step):
        st, body = dev.json("POST", f"/api/ota?op=chunk&offset={off}", head[off : off + step])
        assert st == 200, body
    st, body = dev.json("POST", "/api/ota?op=commit")
    assert st == 422, body
    st, body = dev.json("GET", "/api/ota")
    assert body["running"] == "factory" and body["state"] == "idle", body

