"""tools/ota_deploy.py and tools/migrate_partitions.py, without a board.

The device side of ota_deploy's HTTP routes went with the network tier; the
BLE update path is proven in QEMU (firmware/esp32_rs/tools/qemu_scenarios/
test_ble_ota.py, which drives ble_ota_deploy itself). What is
pinned here is the part no guest can see: the refusals the tools make on their
own, the order migrate_partitions writes in and the regions it never writes,
and that the token stays out of output and out of world-readable files.
"""

from __future__ import annotations

import csv
import hashlib
import json
import os
import struct
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import migrate_partitions as mp  # noqa: E402
import ota_deploy as od  # noqa: E402


# ---------------------------------------------------------------------------
# A synthetic, valid application image.
# ---------------------------------------------------------------------------


def make_image(elf_sha: bytes = b"\x11" * 32, extra: bytes = b"") -> bytes:
    desc = struct.pack("<IIII", od.APP_DESC_MAGIC, 0, 0, 0) + b"1".ljust(32, b"\0") + b"esp32tap".ljust(32, b"\0")
    desc += b"\0" * 16 + b"\0" * 16 + b"v5.5".ljust(32, b"\0") + elf_sha + b"\0" * 64
    seg = desc + extra
    seg += b"\0" * (-len(seg) % 4)
    header = bytes([0xE9, 1, 2, 0x4F]) + b"\0" * 4 + bytes([0xEE, 0, 0, 0]) + b"\x09\x00" + b"\0" * 9 + b"\x01"
    assert len(header) == 24
    body = header + struct.pack("<II", 0x3C000020, len(seg)) + seg
    body += b"\0" * (15 - len(body) % 16)
    c = 0xEF
    for b in seg:
        c ^= b
    body += bytes([c])
    return body + hashlib.sha256(body).digest()


def test_a_valid_image_parses_and_reports_its_elf_sha():
    img = od.parse_image(make_image(b"\xab" * 32))
    assert img.build == "ab" * 32
    assert not img.test_image and not img.devkit_image


@pytest.mark.parametrize("where", ["checksum", "digest", "magic", "desc"])
def test_a_damaged_image_is_refused(where):
    d = bytearray(make_image())
    if where == "checksum":
        d[od.ELF_SHA_OFFSET] ^= 1  # data changes, checksum does not
    elif where == "digest":
        d[-1] ^= 1
    elif where == "magic":
        d[0] = 0
    else:
        d[od.APP_DESC_OFFSET] ^= 1
        at = od.checksum_offset(bytes(d))
        d[at] ^= 1
        d[at + 1 :] = hashlib.sha256(bytes(d[: at + 1])).digest()
    with pytest.raises(od.DeployError):
        od.parse_image(bytes(d))


# ---------------------------------------------------------------------------
# ota_deploy against a fake device.
# ---------------------------------------------------------------------------


class FakeDevice:
    """Answers the routes ota_deploy uses, from a script of states."""

    def __init__(self, *, speed=0.0, running=False, relay=False, backup_status=200, fail_chunk_at=None):
        self.speed, self.running, self.relay = speed, running, relay
        self.backup_status = backup_status
        self.fail_chunk_at = fail_chunk_at
        self.received = 0
        self.calls: list[tuple[str, str]] = []
        self.build = "00" * 32
        self.new_build = None
        self.restored: list[tuple[str, bytes]] = []

    def close(self):
        pass

    def request(self, method, path, body=None, auth=True):
        st, doc = self.json(method, path, body, auth)
        return st, json.dumps(doc).encode()

    def json(self, method, path, body=None, auth=True):
        self.calls.append((method, path))
        if path == "/api/status":
            return 200, {"speed": self.speed, "emu_speed_mph": self.speed, "relay": self.relay}
        if path == "/api/program":
            return 200, {"running": self.running}
        if path == "/api/backup":
            if self.backup_status != 200:
                return self.backup_status, {"error": "no"}
            return 200, {"format": "esp32tap-backup", "version": 1, "build": self.build,
                         "history": [], "workouts": ["01aa"], "runs": []}
        if path == "/api/ota" and method == "GET":
            if self.new_build:
                return 200, {"build": self.new_build, "confirmed": True, "running": "ota_0", "state": "idle"}
            return 200, {"build": self.build, "state": "receiving", "received": self.received}
        if path.startswith("/api/ota?op=begin"):
            return 200, {"ok": True, "slot": "ota_0", "chunk_max": 4096}
        if path.startswith("/api/ota?op=chunk"):
            off = int(path.rsplit("=", 1)[1])
            assert off == self.received, (off, self.received)
            if self.fail_chunk_at == off:
                self.fail_chunk_at = None
                self.received += 100  # the device wrote part of it
                return 408, {"error": "late"}
            self.received += len(body)
            return 200, {"received": self.received}
        if path == "/api/ota?op=commit":
            return 202, {"ok": True, "restarting": True}
        if path.startswith("/api/restore"):
            self.restored.append((path.split("=", 1)[1], body))
            if getattr(self, "full", False) and path.endswith("=workouts"):
                return 200, {"ok": False, "error": "Saved workouts are full. Delete one to save another."}
            return 200, {"result": "added"}
        raise AssertionError(path)


def test_deploy_refuses_while_the_belt_moves_before_touching_anything(tmp_path):
    dev = FakeDevice(speed=2.5)
    with pytest.raises(od.DeployError, match="moving"):
        od.deploy(dev, od.parse_image(make_image()), tmp_path, allow_test_image=False)
    assert not any("op=" in p or p == "/api/backup" for _, p in dev.calls)


def test_deploy_refuses_while_a_program_runs(tmp_path):
    dev = FakeDevice(running=True)
    with pytest.raises(od.DeployError, match="program"):
        od.deploy(dev, od.parse_image(make_image()), tmp_path, allow_test_image=False)


def test_a_failed_backup_stops_the_update(tmp_path):
    dev = FakeDevice(backup_status=409)
    with pytest.raises(od.DeployError, match="backup"):
        od.deploy(dev, od.parse_image(make_image()), tmp_path, allow_test_image=False)
    assert not any("op=begin" in p for _, p in dev.calls)


def test_a_test_image_is_never_sent_without_the_test_flag(tmp_path):
    img = od.parse_image(make_image(extra=od.TEST_IMAGE_MARK))
    assert img.test_image
    dev = FakeDevice()
    with pytest.raises(od.DeployError, match="QEMU"):
        od.deploy(dev, img, tmp_path, allow_test_image=False)
    assert dev.calls == []


def test_backup_then_upload_then_poll(tmp_path, monkeypatch):
    monkeypatch.setattr(od.time, "sleep", lambda _s: None)
    img = od.parse_image(make_image(b"\x22" * 32, extra=b"x" * 9000))
    dev = FakeDevice(fail_chunk_at=4096)

    real_commit = dev.json

    def json_and_reboot(method, path, body=None, auth=True):
        out = real_commit(method, path, body, auth)
        if path == "/api/ota?op=commit":
            dev.new_build = img.build
        return out

    dev.json = json_and_reboot
    after = od.deploy(dev, img, tmp_path, allow_test_image=False)
    assert after["build"] == img.build
    assert dev.received == len(img.data), "the upload did not resume from what the device wrote"
    order = [p for _, p in dev.calls]
    assert order.index("/api/backup") < next(i for i, p in enumerate(order) if "op=begin" in p)
    (backup,) = tmp_path.glob("esp32tap-*.json")
    assert backup.stat().st_mode & 0o777 == 0o600


def test_deploy_refuses_early_when_relay_is_engaged_at_zero(tmp_path, monkeypatch):
    """bd precor-9_3x-indx: hold-at-0 keeps speed=0 but relay=true, which
    blocks OTA restart until a console press or board reset. Refuse before
    taking a backup or uploading chunks, with actionable guidance."""
    monkeypatch.setattr(od.time, "sleep", lambda _s: None)
    clock = [0.0]
    monkeypatch.setattr(od.time, "monotonic", lambda: clock.__setitem__(0, clock[0] + 60.0) or clock[0])
    dev = FakeDevice(speed=0.0, running=False, relay=True)
    with pytest.raises(od.DeployError) as exc:
        od.deploy(dev, od.parse_image(make_image()), tmp_path, allow_test_image=False)
    msg = str(exc.value).lower()
    assert "relay" in msg and ("console" in msg or "reset" in msg), msg
    assert not any("op=" in p or p == "/api/backup" for _, p in dev.calls)


def test_wait_for_build_reports_refusal_immediately_even_with_prior_rollback_or_non_staged_state(monkeypatch):
    """bd precor-9_3x-indx: wait_for_build must fail on the first poll when
    GET /api/ota carries a non-null refusal — never hang until timeout when
    state != 'staged' and never misreport a prior rolled_back slot as a new
    rollback."""
    polls = 0
    monkeypatch.setattr(od.time, "sleep", lambda _s: None)
    clock = [0.0]

    def fake_mono():
        clock[0] += 2.0
        return clock[0]

    monkeypatch.setattr(od.time, "monotonic", fake_mono)

    class RefusingDevice:
        def __init__(self, doc):
            self.doc = doc

        def close(self):
            pass

        def json(self, method, path, body=None, auth=True):
            nonlocal polls
            assert method == "GET" and path == "/api/ota"
            polls += 1
            return 200, self.doc

    old = "00" * 32
    new = "22" * 32

    # Case 1: staged + refusal='relay engaged' alongside an earlier rolled_back slot.
    polls = 0
    dev = RefusingDevice({
        "ok": True,
        "build": old,
        "running": "ota_0",
        "confirmed": True,
        "rolled_back": "ota_1",
        "state": "staged",
        "slot": "ota_1",
        "refusal": "relay engaged",
    })
    with pytest.raises(od.DeployError) as exc:
        od.wait_for_build(dev, new, old, timeout=20.0)
    assert polls == 1
    msg = str(exc.value).lower()
    assert "relay engaged" in msg and ("console" in msg or "reset" in msg), msg

    # Case 2: non-staged state ('receiving') with refusal='belt moving' (ota.rs:800-802).
    polls = 0
    dev2 = RefusingDevice({
        "ok": True,
        "build": old,
        "running": "ota_0",
        "confirmed": True,
        "rolled_back": None,
        "state": "receiving",
        "slot": "ota_1",
        "refusal": "belt moving",
    })
    with pytest.raises(od.DeployError) as exc2:
        od.wait_for_build(dev2, new, old, timeout=20.0)
    assert polls == 1, f"hung polling instead of failing immediately (polls={polls})"
    assert "belt moving" in str(exc2.value).lower(), exc2.value


def test_wait_for_build_does_not_false_rollback_while_staged_before_reboot(monkeypatch):
    """A pre-existing rolled_back slot in otadata must not trip rollback while
    the device is still staged (pre-reboot), and MUST still trip rollback once
    the device reboots back to old with state='idle'."""
    monkeypatch.setattr(od.time, "sleep", lambda _s: None)
    old, new = "00" * 32, "22" * 32

    class ScriptedDevice:
        def __init__(self, responses):
            self.responses = list(responses)

        def close(self):
            pass

        def json(self, method, path, body=None, auth=True):
            return 200, self.responses.pop(0)

    # Pre-existing rolled_back while still staged -> wait -> boots new confirmed.
    dev_ok = ScriptedDevice([
        {"build": old, "confirmed": True, "rolled_back": "ota_0", "state": "staged", "slot": "ota_1", "refusal": None},
        {"build": new, "confirmed": True, "rolled_back": None, "running": "ota_1", "state": "idle", "refusal": None},
    ])
    res = od.wait_for_build(dev_ok, new, old, timeout=30.0)
    assert res["build"] == new and res["confirmed"] is True

    # Real rollback: rebooted to old with state='idle' and rolled_back set.
    dev_rb = ScriptedDevice([
        {"build": old, "confirmed": True, "rolled_back": "ota_1", "running": "ota_0", "state": "idle", "refusal": None},
    ])
    with pytest.raises(od.DeployError, match="rolled back"):
        od.wait_for_build(dev_rb, new, old, timeout=30.0)


def test_main_deploy_exits_nonzero_and_prints_refusal_on_post_commit_relay_engaged(tmp_path, monkeypatch, capsys):
    """End-to-end CLI check: relay engages between upload and restart_into(),
    commit answers 202, and GET /api/ota reports state=staged refusal='relay engaged'.
    main() must print the refusal + guidance to stderr and return 1 immediately."""
    monkeypatch.setattr(od.time, "sleep", lambda _s: None)
    monkeypatch.setenv("ESP32TAP_OTA_TOKEN", "aa" * 32)
    img_bytes = make_image(b"\x33" * 32, extra=b"z" * 5000)
    img_path = tmp_path / "esp32tap.bin"
    img_path.write_bytes(img_bytes)

    dev = FakeDevice()
    real_json = dev.json
    committed = False

    def json_refuse_after_commit(method, path, body=None, auth=True):
        nonlocal committed
        if path == "/api/ota" and method == "GET" and committed:
            return 200, {
                "ok": True,
                "build": dev.build,
                "running": "ota_0",
                "confirmed": True,
                "rolled_back": None,
                "state": "staged",
                "slot": "ota_1",
                "refusal": "relay engaged",
            }
        out = real_json(method, path, body, auth)
        if path == "/api/ota?op=commit":
            committed = True
        return out

    dev.json = json_refuse_after_commit
    monkeypatch.setattr(od, "Device", lambda *a, **kw: dev)

    rc = od.main(["--host", "192.0.2.1", "deploy", "--skip-backup", str(img_path)])
    captured = capsys.readouterr()
    assert rc == 1
    assert "100%" in captured.out
    assert "relay engaged" in captured.err.lower()
    assert "console" in captured.err.lower() or "reset" in captured.err.lower()


def test_commit_409_relay_engaged_includes_hold_at_zero_guidance(tmp_path):
    """If the relay engages mid-upload and POST /api/ota?op=commit answers 409,
    upload() must include hold-at-0 console/reset guidance in the DeployError."""
    dev = FakeDevice()
    real_json = dev.json

    def json_409_commit(method, path, body=None, auth=True):
        if path == "/api/ota?op=commit":
            return 409, {"ok": False, "error": "the relay is engaged; stop the belt and wait for it to release"}
        return real_json(method, path, body, auth)

    dev.json = json_409_commit
    img = od.parse_image(make_image(b"\x44" * 32, extra=b"y" * 5000))
    with pytest.raises(od.DeployError) as exc:
        od.upload(dev, img, progress=lambda _m: None)
    msg = str(exc.value).lower()
    assert "commit refused (409)" in msg and "relay" in msg and ("console" in msg or "reset" in msg), msg


def test_upload_prints_100_percent_and_surfaces_refusal_if_commit_response_drops():
    """On a >10-chunk upload the last chunk can be <10% past 90%, so upload()
    must still report 100%, and if the commit response drops on the wire after
    the device staged with refusal='relay engaged', upload() must surface that
    refusal immediately instead of crashing silently or hanging."""
    dev = FakeDevice()
    real_json = dev.json
    commit_attempted = False

    def json_drop_commit(method, path, body=None, auth=True):
        nonlocal commit_attempted
        if path == "/api/ota?op=commit":
            commit_attempted = True
            raise ConnectionResetError("connection lost during commit")
        if path == "/api/ota" and method == "GET" and commit_attempted:
            return 200, {
                "ok": True,
                "build": dev.build,
                "running": "ota_0",
                "confirmed": True,
                "rolled_back": None,
                "state": "staged",
                "slot": "ota_1",
                "refusal": "relay engaged",
            }
        return real_json(method, path, body, auth)

    dev.json = json_drop_commit
    lines: list[str] = []
    # ~50 KB -> 13 chunks of 4096 B; last progress step before 100% is ~92%.
    img = od.parse_image(make_image(b"\x55" * 32, extra=b"q" * 50_000))
    with pytest.raises(od.DeployError) as exc:
        od.upload(dev, img, progress=lines.append)
    assert any("100%" in line for line in lines), lines
    msg = str(exc.value).lower()
    assert "relay engaged" in msg and ("console" in msg or "reset" in msg), msg

    # If the commit drops and /api/ota shows idle with no refusal on old build,
    # fail fast with commit failed rather than pretending it is restarting.
    dev2 = FakeDevice()
    real_json2 = dev2.json
    dropped = False

    def json_drop_idle(method, path, body=None, auth=True):
        nonlocal dropped
        if path == "/api/ota?op=commit":
            dropped = True
            raise ConnectionResetError("dropped")
        if path == "/api/ota" and method == "GET" and dropped:
            return 200, {"ok": True, "build": dev2.build, "state": "idle", "refusal": None}
        return real_json2(method, path, body, auth)

    dev2.json = json_drop_idle
    with pytest.raises(od.DeployError, match="commit failed"):
        od.upload(dev2, od.parse_image(make_image(b"\x66" * 32)), progress=lambda _m: None)


def test_restore_replays_each_set_oldest_first():
    dev = FakeDevice()
    doc = {"format": "esp32tap-backup", "history": ["01", "02"], "workouts": ["0a", "0b", "0c"], "runs": ["ff"]}
    od.restore(dev, doc)
    assert dev.restored == [("history", b"\x02"), ("history", b"\x01"), ("workouts", b"\x0c"),
                            ("workouts", b"\x0b"), ("workouts", b"\x0a"), ("runs", b"\xff")]


def test_a_refused_record_is_not_counted_as_restored():
    """The device answers a full saved-workout set with 200 and ok:false (the
    save path's sentence). That is a refusal, not an addition."""
    dev = FakeDevice()
    dev.full = True
    doc = {"format": "esp32tap-backup", "history": ["01"], "workouts": ["0a", "0b"], "runs": []}
    counts = od.restore(dev, doc)
    assert counts.get("added") == 1 and counts.get("refused") == 2, counts


def test_the_token_file_must_be_private_and_well_formed(tmp_path, monkeypatch):
    monkeypatch.delenv("ESP32TAP_OTA_TOKEN", raising=False)
    f = tmp_path / "tok"
    f.write_text("ab" * 32)
    os.chmod(f, 0o644)
    with pytest.raises(od.DeployError, match="chmod"):
        od.load_token(f)
    os.chmod(f, 0o600)
    assert od.load_token(f) == "ab" * 32
    f.write_text("xyz")
    with pytest.raises(od.DeployError, match="64 hex"):
        od.load_token(f)


def test_the_token_goes_only_in_the_authorization_header(monkeypatch, capsys):
    sent: list[bytes] = []

    class Conn:
        sock = None

        def putrequest(self, method, path, **_k):
            sent.append(f"{method} {path}".encode())

        def putheader(self, k, v):
            sent.append(f"{k}: {v}".encode())

        def endheaders(self):
            pass

        def send(self, b):
            sent.append(b)

        def getresponse(self):
            class R:
                status = 200

                def read(self):
                    return b"{}"

                def getheader(self, *_a):
                    return ""

            return R()

    token = "cd" * 32
    dev = od.Device("h", 1, token, pins=None)
    dev.conn = Conn()
    dev.json("GET", "/api/ota")
    assert [s for s in sent if token.encode() in s] == [f"Authorization: Bearer {token}".encode()]
    dev.json("GET", "/api/status", auth=False)
    assert sum(token.encode() in s for s in sent) == 1
    assert token not in capsys.readouterr().out


# ---------------------------------------------------------------------------
# migrate_partitions.
# ---------------------------------------------------------------------------


def table_blob(parts) -> bytes:
    out = b""
    for p in parts:
        out += struct.pack("<HBBII", 0x50AA, p.type, p.subtype, p.offset, p.size) + p.label.encode().ljust(16, b"\0") + b"\0" * 4
    return out + b"\xff" * (mp.TABLE_SIZE - len(out))


NEW_TABLE = mp.OLD_TABLE + (
    mp.Part("otadata", 1, 0x00, 0x310000, 0x2000),
    mp.Part("otatok", 1, 0x02, 0x312000, 0x3000),
    mp.Part("ota_0", 0, 0x10, 0x320000, 0x200000),
    mp.Part("ota_1", 0, 0x11, 0x520000, 0x200000),
)


def test_the_tracked_csv_keeps_the_old_partitions_in_place():
    rows = []
    for line in (ROOT / "firmware/esp32_rs/partitions_esp32tap.csv").read_text().splitlines():
        if line.strip() and not line.startswith("#"):
            rows.append([c.strip() for c in line.split(",")])
    types = {"app": 0, "data": 1}
    subtypes = {"nvs": 2, "phy": 1, "factory": 0, "littlefs": 0x83, "ota": 0, "ota_0": 0x10, "ota_1": 0x11}
    parsed = tuple(mp.Part(r[0], types[r[1]], subtypes[r[2]], int(r[3], 16), int(r[4], 16)) for r in rows)
    assert parsed == NEW_TABLE
    # App partitions 64 KB aligned, nothing overlapping, all inside 8 MB.
    spans = sorted((p.offset, p.offset + p.size) for p in parsed)
    assert all(a[1] <= b[0] for a, b in zip(spans, spans[1:]))
    assert spans[-1][1] <= 8 * 1024 * 1024
    assert all(p.offset % 0x10000 == 0 for p in parsed if p.type == 0)


def make_bundle(tmp_path, *, table=NEW_TABLE, rollback=True, test=False) -> Path:
    b = tmp_path / "bundle"
    b.mkdir()
    (b / "bootloader.bin").write_bytes(b"BOOT" * 100)
    (b / "partition-table.bin").write_bytes(table_blob(table))
    (b / "esp32tap.bin").write_bytes(b"APP" * 100 + (mp.TEST_IMAGE_MARK if test else b""))
    (b / "sdkconfig").write_text("CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE=y\n" if rollback else "\n")
    return b


@pytest.mark.parametrize("bad", ["test", "no_rollback", "moved_storage", "no_otatok"])
def test_a_bundle_that_would_lose_data_or_brick_is_refused(tmp_path, bad):
    table = NEW_TABLE
    if bad == "moved_storage":
        table = (*mp.OLD_TABLE[:3], mp.Part("storage", 1, 0x83, 0x220000, 0x100000), *NEW_TABLE[4:])
    if bad == "no_otatok":
        table = tuple(p for p in NEW_TABLE if p.label != "otatok")
    b = make_bundle(tmp_path, table=table, rollback=bad != "no_rollback", test=bad == "test")
    with pytest.raises(mp.MigrateError):
        mp.check_bundle(b)


class FakeFlash:
    """An 8 MB part behind a fake esptool, recording every write."""

    def __init__(self, table):
        self.mem = bytearray(b"\xff" * 0x800000)
        self.mem[0x8000 : 0x9000] = table_blob(table)
        self.mem[0x9000 : 0xF000] = os.urandom(0x6000)
        self.mem[0x210000 : 0x310000] = os.urandom(0x100000)
        self.writes: list[tuple[str, int, int]] = []

    def run(self, cmd, check, env, **_k):
        assert "ESP32TAP_OTA_TOKEN" not in env
        if cmd[1:3] == ["-m", "esp_idf_nvs_partition_gen"]:
            rows = list(csv.reader(open(cmd[4])))
            assert rows[1] == ["esp32tap", "namespace", "", ""]
            assert rows[2][:3] == ["ota_token", "data", "hex2bin"] and len(rows[2][3]) == 64
            assert os.stat(cmd[4]).st_mode & 0o077 == 0
            Path(cmd[5]).write_bytes(b"TOK" + bytes.fromhex(rows[2][3]))
            return subprocess.CompletedProcess(cmd, 0)
        args = cmd[cmd.index("--after") + 2 :]
        op = args[0]
        if op == "read_flash":
            off, size, out = int(args[1], 16), int(args[2], 16), args[3]
            Path(out).write_bytes(bytes(self.mem[off : off + size]))
        elif op == "write_flash":
            off, data = int(args[1], 16), Path(args[2]).read_bytes()
            self.mem[off : off + len(data)] = data
            self.writes.append(("write", off, len(data)))
        elif op == "erase_region":
            off, size = int(args[1], 16), int(args[2], 16)
            self.mem[off : off + size] = b"\xff" * size
            self.writes.append(("erase", off, size))
        return subprocess.CompletedProcess(cmd, 0)


def test_migrate_backs_up_then_writes_in_a_bootable_order_and_never_touches_user_data(tmp_path, monkeypatch, capsys):
    flash = FakeFlash(mp.OLD_TABLE)
    nvs, storage = bytes(flash.mem[0x9000:0xF000]), bytes(flash.mem[0x210000:0x310000])
    monkeypatch.setattr(mp.subprocess, "run", flash.run)
    bundle, backups, tok = make_bundle(tmp_path), tmp_path / "bk", tmp_path / "cfg" / "ota_token"
    work = tmp_path / "w"
    work.mkdir()

    mp.migrate("/dev/null", bundle, work, backups, tok, rotate=False)

    assert [(k, hex(o)) for k, o, _ in flash.writes] == [
        ("write", "0x10000"), ("erase", "0x310000"), ("write", "0x312000"), ("write", "0x8000"), ("write", "0x0"),
    ]
    for _, off, size in flash.writes:
        assert off + size <= 0x9000 or off >= 0x310000 or 0x10000 <= off < 0x210000, hex(off)
    assert bytes(flash.mem[0x9000:0xF000]) == nvs and bytes(flash.mem[0x210000:0x310000]) == storage
    assert mp.parse_table(bytes(flash.mem[0x8000:0x9000])) == list(NEW_TABLE)
    assert {p.read_bytes() for p in backups.glob("nvs-*.bin")} == {nvs}
    assert {p.read_bytes() for p in backups.glob("storage-*.bin")} == {storage}
    assert all(p.stat().st_mode & 0o077 == 0 for p in backups.iterdir())
    token = tok.read_text().strip()
    assert tok.stat().st_mode & 0o777 == 0o600 and len(token) == 64
    assert bytes(flash.mem[0x312000:0x312003]) == b"TOK"
    assert token not in capsys.readouterr().out


def test_migrate_refuses_a_board_it_does_not_recognise(tmp_path, monkeypatch):
    odd = (*mp.OLD_TABLE[:3], mp.Part("storage", 1, 0x83, 0x210000, 0x80000))
    flash = FakeFlash(odd)
    monkeypatch.setattr(mp.subprocess, "run", flash.run)
    work = tmp_path / "w"
    work.mkdir()
    with pytest.raises(mp.MigrateError, match="not the pre-OTA table"):
        mp.migrate("/dev/null", make_bundle(tmp_path), work, tmp_path / "bk", tmp_path / "t", rotate=False)
    assert flash.writes == []


def test_an_existing_token_is_reused_unless_rotated(tmp_path):
    f = tmp_path / "t"
    a = mp.load_or_make_token(f, rotate=False)
    assert mp.load_or_make_token(f, rotate=False) == a
    assert mp.load_or_make_token(f, rotate=True) != a


def test_a_silent_reconnect_is_pinned_before_the_token_is_sent(tmp_path, monkeypatch):
    """http.client reopens a dropped socket by itself on the next request. That
    reconnect must go through the pin check too, or the token goes to whoever
    answers (codex review, WP-I1)."""
    import http.client
    import io

    sent: list[bytes] = []

    class Sock:
        def sendall(self, b):
            sent.append(bytes(b))

        def getpeercert(self, binary_form=False):
            return b"some other certificate"

        def makefile(self, *_a, **_k):
            return io.BytesIO(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}")

        def close(self):
            pass

    def fake_connect(self):
        self.sock = Sock()

    monkeypatch.setattr(http.client.HTTPSConnection, "connect", fake_connect)
    pins = tmp_path / "pins.json"
    first = hashlib.sha256(b"some other certificate").hexdigest()
    pins.write_text(json.dumps({"h:1": first}))
    token = "ef" * 32
    dev = od.Device("h", 1, token, pins=pins)
    dev._connect()  # pinned: the first certificate matches
    # The device is replaced (or an attacker answers) and the socket drops.
    pins.write_text(json.dumps({"h:1": "00" * 32}))
    dev.conn.sock = None
    with pytest.raises(od.DeployError, match="different certificate"):
        dev.json("GET", "/api/ota")
    assert not any(token.encode() in s for s in sent), "the token went out on an unpinned connection"
