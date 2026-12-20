"""Over-the-air update over BLE (`ble/ota_ble.rs`), on a real guest.

What has to be true, each shown on a real guest:

* an update is refused without the device's token: a BEGIN whose HMAC is
  not made with the key derived from the `otatok` token is refused, and a
  device with no token refuses everything;
* nothing is written while the belt moves: BEGIN is refused, an upload in
  flight is DROPPED by the next window, and a COMMIT that would restart is
  refused;
* an uploaded image is verified, booted, CONFIRMED, and reported by its build
  id (the ELF SHA-256 in its app descriptor), driven end to end by the real
  tool, hardware/Esp32Tap/tools/ble_ota_deploy.py;
* an image that boots but never confirms is ROLLED BACK by the bootloader on
  the next reset (CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE), and an upload of
  only the head of the image the slot still holds does not verify against
  the stale bytes after it.

The "new" image is the running test image with one byte of its ELF SHA-256
changed and its checksum and digest recomputed: a different build id, the same
code. Building a second firmware for the test would cost minutes and prove
nothing more about the update path.

BLE-specific (QEMU has no radio; qemu_test/ext/ota.rs):

* Requests reach `ble::ota_ble` through `QT ble_gatt_w`/`ble_gatt_r`, the
  dispatchers the GATT access callback calls. Acknowledgements are the
  `QTOTAACK` lines `notify_ota_ctrl` prints in the test image.
* Image bytes go through `QT ota_feed`, which reads them from the guest's
  `factory` partition and makes the same `write_data` calls a peer's 240-byte
  OTA_DATA packets make; bytes that differ from `factory` go as ordinary
  OTA_DATA writes (blec.ota_deliver_window). A QT line carries at most 117
  data bytes, and ~7400 sequential shim round trips per image (~14 min) is
  not a test. The window CRC and whole-image SHA-256 still decide.
* Production confirms a boot when advertising starts (`ble::on_sync`). QEMU
  never advertises, so a reconnect is `QT ota_confirm_request` (the same
  `request_confirm_boot`), and the rollback case is a boot that never gets
  it: the stand-in for the HTTP image's `QT ota_noconfirm`. Everything else
  (otadata, PENDING_VERIFY, the bootloader's ABORTED decision, the fall back
  to `factory`) is the real IDF path.
* The token is provisioned with `QT ota_token` into the `otatok` partition,
  as the USB tool writes it, and read back by the production boot path after
  a reset.

repro: env -C tools/qemu_scenarios python3 -m pytest test_ble_ota.py -q -n 4
"""

from __future__ import annotations

import asyncio
import hashlib
import secrets
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import blec  # noqa: E402
from blec import proto  # noqa: E402
from conftest import *  # noqa: F401,F403,E402

CONN = 1
WIRE_3 = b"[hmph:12C]"  # 3.00 mph on the motor line
#: `ble::ota_ble::IMAGE_MIN`: the smallest BEGIN size the board accepts.
IMAGE_MIN = 64 * 1024
#: `ble::ota_ble::AUTH_MAX_FAILS` / `AUTH_LOCKOUT_US`.
AUTH_MAX_FAILS = 3
AUTH_LOCKOUT_US = 5_000_000


def restarted(s, mark: int) -> None:
    s.wait_log(blec.BOOT_BANNER, timeout=180, since_line=mark)
    s.wait_log(blec.BOOT_DONE, timeout=180, since_line=mark)


def provisioned(qemu):
    """A booted guest whose `otatok` holds a fresh random token, read back by
    the production boot path after a reset. Returns (session, K_ota, token).
    The guest is NOT armed: a reset with the console stream running hangs it
    (blec.boot), so a scenario that drives the belt arms it afterwards."""
    s = blec.boot(qemu, armed=False)
    token = secrets.token_bytes(32)
    s.cmd_ok(f"QT ota_token {token.hex()}")
    mark = s.line_count()
    s.cmd("QT reboot")
    restarted(s, mark)
    s.wait_log(r"ota_ble: K_ota derived from otatok", timeout=30, since_line=mark)
    assert_token_never_printed(s, token)
    return s, proto.derive_ota_key(token), token


def assert_token_never_printed(s, token: bytes) -> None:
    raw = s.raw0()
    assert token.hex().encode() not in raw.lower() and token not in raw, "the token reached the console"


def running_image(bundle: Path) -> bytes:
    return (bundle / "esp32tap.bin").read_bytes()


def ack_of(ack) -> tuple[int, int, int]:
    return (ack.op_ack, ack.status, ack.received)


def assert_nothing_committed(s, boots_before: int) -> None:
    """The boot slot is still `factory` and the guest never restarted."""
    st = blec.ota_state(s)
    assert st["running"] == "factory" and st["boot"] == "factory", st
    assert blec.boots(s) == boots_before, "the guest restarted"


def test_every_route_refuses_without_the_token(qemu, _verified_test_bundle):
    s = blec.boot(qemu, armed=False)
    s.wait_log(r"ota_ble: no otatok provisioned; BLE OTA will refuse BEGIN", timeout=30)
    image = running_image(_verified_test_bundle)
    digest = hashlib.sha256(image).digest()

    # Nothing provisioned: BEGIN refuses, whatever MAC is presented.
    for key in (bytes(32), proto.derive_ota_key(bytes(32)), secrets.token_bytes(32)):
        mark = s.line_count()
        att, ack = blec.ota_begin(s, CONN, key, len(image), digest)
        assert att == 0 and ack_of(ack) == (proto.OTA_NOTIFY_BEGIN_ACK, blec.ATT_ERR_AUTH_REQUIRED, 0), ack
        st = blec.ota_status(s, CONN)
        assert (st.state, st.refusal, st.received) == (blec.OTA_STATE_IDLE, blec.ATT_ERR_AUTH_REQUIRED, 0), st
        s.wait_log(r"ota_ble: BEGIN refused — no otatok provisioned", timeout=10, since_line=mark)
    # ...and every other request finds no session to act on.
    window = image[: proto.OTA_WINDOW_SIZE]
    for payload in (proto.encode_ota_sync_window(0, proto.crc32_ieee(window)), proto.encode_ota_commit()):
        assert blec.ota_ctrl(s, CONN, payload) == (blec.ATT_ERR_NOT_OWNER, None), payload.hex()
    assert blec.gatt_write(s, CONN, blec.CHAR_OTA_DATA, b"\x00\x00" + window[:64]) == blec.ATT_ERR_NOT_OWNER

    # Provisioned (and read back by the next boot through the production path).
    token = secrets.token_bytes(32)
    s.cmd_ok(f"QT ota_token {token.hex()}")
    mark = s.line_count()
    s.cmd("QT reboot")
    restarted(s, mark)
    s.wait_log(r"ota_ble: K_ota derived from otatok", timeout=30, since_line=mark)
    key = proto.derive_ota_key(token)

    # Wrong MACs: another token's key, the right key over a nonce the board
    # has already re-rolled, and the right key binding a different size from
    # the one BEGIN carries. Each refusal re-rolls the nonce.
    stale = None  # the nonce the first refusal re-rolled
    other = proto.derive_ota_key(secrets.token_bytes(32))
    bad = (
        ("another token", lambda n: proto.ota_begin_hmac(other, n, len(image), digest)),
        ("a stale nonce", lambda n: proto.ota_begin_hmac(key, stale, len(image), digest)),
        ("another size", lambda n: proto.ota_begin_hmac(key, n, len(image) + 1, digest)),
    )
    assert len(bad) == AUTH_MAX_FAILS
    t_first_lock = None
    for i, (what, mac_of) in enumerate(bad):
        nonce = blec.ota_status(s, CONN).nonce
        if i == len(bad) - 1:
            t_first_lock = s.state()["t_us"]
        mark = s.line_count()
        att, ack = blec.ota_ctrl(s, CONN, proto.encode_ota_begin(len(image), digest, mac_of(nonce)))
        assert att == 0 and ack_of(ack) == (proto.OTA_NOTIFY_BEGIN_ACK, blec.ATT_ERR_AUTH_REQUIRED, 0), (what, ack)
        st = blec.ota_status(s, CONN)
        assert (st.state, st.refusal) == (blec.OTA_STATE_IDLE, blec.ATT_ERR_AUTH_REQUIRED), (what, st)
        assert st.nonce != nonce, f"{what}: the refusal did not re-roll the nonce"
        s.wait_log(r"ota_ble: BEGIN refused — bad HMAC", timeout=10, since_line=mark)
        if i == 0:
            stale = nonce

    # Three failures lock BEGIN out: even the right MAC is refused within
    # AUTH_LOCKOUT_US (on the guest clock, both sides of the attempt) ...
    att, ack = blec.ota_begin(s, CONN, key, len(image), digest)
    t_locked = s.state()["t_us"]
    assert t_locked - t_first_lock < AUTH_LOCKOUT_US, f"attempt landed {t_locked - t_first_lock} us after the lock"
    assert att == 0 and ack_of(ack) == (proto.OTA_NOTIFY_BEGIN_ACK, blec.ATT_ERR_AUTH_REQUIRED, 0), ack
    assert blec.ota_status(s, CONN).state == blec.OTA_STATE_IDLE
    # ... and accepted once the lockout has passed.
    blec.wait_guest_time_delta(s, AUTH_LOCKOUT_US + 500_000, timeout=120)
    mark = s.line_count()
    att, ack = blec.ota_begin(s, CONN, key, len(image), digest)
    assert att == 0 and ack_of(ack) == (proto.OTA_NOTIFY_BEGIN_ACK, 0, 0), ack
    st = blec.ota_status(s, CONN)
    assert (st.state, st.refusal, st.received) == (blec.OTA_STATE_RECEIVING, 0, 0), st
    s.wait_log(rf"ota_ble: BEGIN accepted \({len(image)} B\)", timeout=10, since_line=mark)
    att, ack = blec.ota_ctrl(s, CONN, proto.encode_ota_abort())
    assert att == 0 and ack_of(ack) == (proto.OTA_NOTIFY_ABORT_ACK, 0, 0), ack
    assert blec.ota_status(s, CONN).state == blec.OTA_STATE_IDLE
    assert_token_never_printed(s, token)


def test_belt_refusals(qemu, _verified_test_bundle):
    """The OTA half of test_belt_refusals_then_backup_restore_round_trip.
    Backup and restore went with the network tier (no BLE twin)."""
    s, key, _ = provisioned(qemu)
    blec.arm(s)
    image = running_image(_verified_test_bundle)
    factory = image
    digest = hashlib.sha256(image).digest()
    boots = blec.boots(s)

    # An upload started while idle...
    att, ack = blec.ota_begin(s, CONN, key, len(image), digest)
    assert att == 0 and ack_of(ack) == (proto.OTA_NOTIFY_BEGIN_ACK, 0, 0), ack
    att, ack = blec.ota_send_window(s, CONN, factory, image, 0)
    assert att == 0 and ack_of(ack) == (proto.OTA_NOTIFY_SYNC_ACK, 0, proto.OTA_WINDOW_SIZE), ack

    tx0 = len(s.tx_bytes())
    assert blec.set_speed(s, CONN, 30) == 0
    blec.wire_wait(s, CONN, WIRE_3, offset=tx0)
    blec.beat(s, CONN)
    hw = s.state()
    assert (hw["mode"], hw["relay"], hw["speed"]) == ("EMULATING", 1, 30), hw

    # ...is dropped by the first window that arrives with the belt moving.
    mark = s.line_count()
    tx1 = len(s.tx_bytes())
    att, ack = blec.ota_send_window(s, CONN, factory, image, proto.OTA_WINDOW_SIZE)
    assert att == 0 and ack_of(ack) == (proto.OTA_NOTIFY_SYNC_ACK, blec.ATT_ERR_BUSY, 0), ack
    st = blec.ota_status(s, CONN)
    assert (st.state, st.refusal, st.received) == (blec.OTA_STATE_IDLE, blec.ATT_ERR_BUSY, 0), st
    s.wait_log(r"ota_ble: upload aborted — belt/program became active", timeout=10, since_line=mark)
    assert_nothing_committed(s, boots)
    # The session is gone: the next window has nothing to land in.
    assert blec.gatt_write(s, CONN, blec.CHAR_OTA_DATA, b"\x00\x00" + image[:64]) == blec.ATT_ERR_NOT_OWNER
    # The refusal left the belt as it was.
    blec.wire_wait(s, CONN, WIRE_3, offset=tx1)
    hw = s.state()
    assert (hw["mode"], hw["relay"], hw["speed"]) == ("EMULATING", 1, 30), hw

    # BEGIN is refused while the belt moves, past a valid MAC.
    tx2 = len(s.tx_bytes())
    blec.beat(s, CONN)
    att, ack = blec.ota_begin(s, CONN, key, len(image), digest)
    assert att == 0 and ack_of(ack) == (proto.OTA_NOTIFY_BEGIN_ACK, blec.ATT_ERR_BUSY, 0), ack
    st = blec.ota_status(s, CONN)
    assert (st.state, st.refusal) == (blec.OTA_STATE_IDLE, blec.ATT_ERR_BUSY), st
    # ... and there is no session for a COMMIT.
    assert blec.ota_ctrl(s, CONN, proto.encode_ota_commit()) == (blec.ATT_ERR_NOT_OWNER, None)
    blec.wire_wait(s, CONN, WIRE_3, offset=tx2)
    assert_nothing_committed(s, boots)

    # A whole image uploaded with the belt handed back...
    assert blec.stop_op(s, CONN, blec.OP_PROXY_HANDBACK) == 0
    blec.wait_beating(s, CONN, lambda: s.state()["mode"] == "PROXY", "the hand-back reaching Proxy")
    hw = s.state()
    assert (hw["relay"], hw["speed"]) == (0, 0), hw
    att, ack = blec.ota_begin(s, CONN, key, len(image), digest)
    assert att == 0 and ack_of(ack) == (proto.OTA_NOTIFY_BEGIN_ACK, 0, 0), ack
    blec.ota_upload(s, CONN, factory, image)
    st = blec.ota_status(s, CONN)
    assert (st.state, st.received) == (blec.OTA_STATE_RECEIVING, len(image)), st

    # ...cannot be committed while the belt moves,
    tx3 = len(s.tx_bytes())
    assert blec.set_speed(s, CONN, 30) == 0
    blec.wire_wait(s, CONN, WIRE_3, offset=tx3)
    blec.beat(s, CONN)
    hw = s.state()
    assert (hw["mode"], hw["relay"], hw["speed"]) == ("EMULATING", 1, 30), hw
    tx4 = len(s.tx_bytes())
    att, ack = blec.ota_ctrl(s, CONN, proto.encode_ota_commit())
    assert att == 0 and ack_of(ack) == (proto.OTA_NOTIFY_COMMIT_ACK, blec.ATT_ERR_BUSY, len(image)), ack
    st = blec.ota_status(s, CONN)
    assert (st.state, st.refusal) == (blec.OTA_STATE_RECEIVING, blec.ATT_ERR_BUSY), st
    assert_nothing_committed(s, boots)
    blec.wire_wait(s, CONN, WIRE_3, offset=tx4)

    # ...nor at zero speed while the relay still holds the belt: the image
    # verifies, and the restart it would need is refused.
    assert blec.set_speed(s, CONN, 0) == 0
    blec.wait_driving(s, CONN, 0, "0 mph in emulate")
    hw = s.state()
    assert (hw["mode"], hw["relay"], hw["speed"]) == ("EMULATING", 1, 0), hw
    mark = s.line_count()
    att, ack = blec.ota_ctrl(s, CONN, proto.encode_ota_commit(), timeout=60)
    assert att == 0 and ack_of(ack) == (proto.OTA_NOTIFY_COMMIT_ACK, blec.ATT_ERR_BUSY, len(image)), ack
    st = blec.ota_status(s, CONN)
    assert (st.state, st.refusal) == (blec.OTA_STATE_VERIFYING, blec.ATT_ERR_BUSY), st
    blec.beat(s, CONN)
    blec.wait_guest_time_delta(s, 1_000_000, timeout=60)
    assert_nothing_committed(s, boots)
    assert blec.log_line_since(s, r"ota_ble: boot partition selected", mark) is None
    hw = s.state()
    assert (hw["mode"], hw["relay"]) == ("EMULATING", 1), hw

    assert blec.stop_op(s, CONN, blec.OP_PROXY_HANDBACK) == 0
    att, ack = blec.ota_ctrl(s, CONN, proto.encode_ota_abort())
    assert att == 0 and ack_of(ack) == (proto.OTA_NOTIFY_ABORT_ACK, 0, 0), ack


def test_an_image_applies_and_the_build_id_changes(qemu, _verified_test_bundle):
    s, key, token = provisioned(qemu)
    factory = running_image(_verified_test_bundle)
    before = blec.ota_state(s)
    assert before["running"] == "factory", before
    old = before["build"]
    image = ota_deploy_image(factory)
    assert image.build != old
    boots = blec.boots(s)

    # Verified before anything boots it (BLE: the windowing is the tool's,
    # the digest is BEGIN's). A window whose bytes do not match its CRC is
    # refused and not counted; an image whose bytes do not match the digest
    # BEGIN carried is refused at COMMIT, with nothing selected.
    head = image.data[:IMAGE_MIN]
    att, ack = blec.ota_begin(s, CONN, key, len(head), hashlib.sha256(head + b"!").digest())
    assert att == 0 and ack_of(ack) == (proto.OTA_NOTIFY_BEGIN_ACK, 0, 0), ack
    window = head[: proto.OTA_WINDOW_SIZE]
    torn = bytearray(window)
    torn[1000] ^= 0x01
    blec.ota_deliver_window(s, CONN, factory, 0, blec.ota_packets(bytes(torn)))
    att, ack = blec.ota_ctrl(s, CONN, proto.encode_ota_sync_window(0, proto.crc32_ieee(window)))
    assert att == 0 and ack_of(ack) == (proto.OTA_NOTIFY_SYNC_ACK, blec.ATT_ERR_BAD_FORMAT, 0), ack
    st = blec.ota_status(s, CONN)
    assert (st.state, st.received) == (blec.OTA_STATE_RECEIVING, 0), st
    blec.ota_upload(s, CONN, factory, head)
    mark = s.line_count()
    att, ack = blec.ota_ctrl(s, CONN, proto.encode_ota_commit(), timeout=60)
    assert att == 0 and ack_of(ack) == (proto.OTA_NOTIFY_COMMIT_ACK, blec.ATT_ERR_BAD_FORMAT, 0), ack
    s.wait_log(r"ota_ble: full-image SHA-256 mismatch", timeout=10, since_line=mark)
    st = blec.ota_status(s, CONN)
    assert (st.state, st.refusal) == (blec.OTA_STATE_IDLE, blec.ATT_ERR_BAD_FORMAT), st
    assert_nothing_committed(s, boots)

    # The whole tool, as an operator runs it: belt check, BEGIN, upload,
    # COMMIT, reconnect, and the poll for the confirmed boot.
    transport = blec.QemuOtaTransport(s, CONN, factory, radio=True)
    after = asyncio.run(
        blec.ble_ota_deploy.ble_deploy(transport, image, token.hex(), allow_test_image=True, progress=lambda _m: None)
    )
    assert (after.state, after.confirmed, after.slot) == (blec.OTA_STATE_IDLE, 1, 0), after
    # Booted from ota_0, still unconfirmed until the radio came up.
    pre = transport.before_confirm
    assert (pre.state, pre.confirmed, pre.slot) == (blec.OTA_STATE_IDLE, 0, 0), pre
    assert blec.boots(s) == boots + 1
    st = blec.ota_state(s)
    assert st["build"] == image.build, st
    assert (st["running"], st["boot"], st["ota0"]) == ("ota_0", "ota_0", "valid"), st
    s.wait_log(rf"ota_ble: BEGIN accepted \({len(image.data)} B\)", timeout=10, since_line=mark)
    s.wait_log(r"ota_ble: boot partition selected; restarting", timeout=10, since_line=mark)
    s.wait_log(r"ota_ble: confirmed running slot 0", timeout=10, since_line=mark)
    assert_token_never_printed(s, token)


def ota_deploy_image(factory: bytes):
    """`factory` under a new build id, parsed by the tool."""
    return blec.ota_deploy.parse_image(blec.with_new_build_id(factory))


def test_an_image_that_never_confirms_is_rolled_back(qemu, _verified_test_bundle):
    s, key, token = provisioned(qemu)
    factory = running_image(_verified_test_bundle)
    old = blec.ota_state(s)["build"]
    image = ota_deploy_image(factory)

    # A board whose radio never comes up after the update: the tool uploads,
    # commits, sees the reboot, and never sees a confirmed boot.
    mark = s.line_count()
    transport = blec.QemuOtaTransport(s, CONN, factory, radio=False)
    with pytest.raises(blec.ble_ota_deploy.DeployError, match="did not confirm"):
        asyncio.run(
            blec.ble_ota_deploy.ble_deploy(
                transport, image, token.hex(), allow_test_image=True, reboot_timeout=10, progress=lambda _m: None
            )
        )
    st = blec.ota_status(s, CONN)
    assert (st.state, st.confirmed, st.slot) == (blec.OTA_STATE_IDLE, 0, 0), st
    ida = blec.ota_state(s)
    assert ida["build"] == image.build and ida["running"] == "ota_0", ida
    assert ida["ota0"] == "pending_verify", ida
    assert blec.log_line_since(s, r"ota_ble: confirmed running slot", mark) is None
    # An unconfirmed image cannot be updated over: BEGIN is refused.
    mark = s.line_count()
    att, ack = blec.ota_begin(s, CONN, key, len(image.data), hashlib.sha256(image.data).digest())
    assert att == 0 and ack_of(ack) == (proto.OTA_NOTIFY_BEGIN_ACK, blec.ATT_ERR_BUSY, 0), ack
    s.wait_log(r"ota_ble: BEGIN refused — running image is PENDING_VERIFY", timeout=10, since_line=mark)

    # A reset before confirmation: the bootloader marks ota_0 ABORTED and boots
    # the previous image.
    mark = s.line_count()
    s.cmd("QT reboot")
    restarted(s, mark)
    st = blec.ota_status(s, CONN)
    assert (st.state, st.slot, st.confirmed) == (blec.OTA_STATE_IDLE, blec.OTA_SLOT_FACTORY, 1), st
    ida = blec.ota_state(s)
    assert ida["build"] == old and ida["running"] == "factory", ida
    assert ida["invalid"] == "ota_0" and ida["ota0"] == "aborted", ida
    # ...and the board says so where a BLE client can read it: the log the
    # app and the tool fetch over BULK_STREAM (LogJson).
    log = blec.read_log_json(s, CONN, 1, max_lines=50)
    assert [ln for ln in log["lines"] if "ota_ble: the image in ota_0 was rolled back" in ln], log["lines"]

    # ota_0 still holds that whole image. An upload of only its first 64 KB
    # must not verify against the stale bytes after it: the verified image
    # has to lie entirely inside what was uploaded.
    head = image.data[:IMAGE_MIN]
    att, ack = blec.ota_begin(s, CONN, key, len(head), hashlib.sha256(head).digest())
    assert att == 0 and ack_of(ack) == (proto.OTA_NOTIFY_BEGIN_ACK, 0, 0), ack
    assert blec.ota_state(s)["next"] == "ota_0"
    blec.ota_upload(s, CONN, factory, head)
    boots = blec.boots(s)
    mark = s.line_count()
    att, ack = blec.ota_ctrl(s, CONN, proto.encode_ota_commit(), timeout=60)
    assert att == 0 and ack_of(ack) == (proto.OTA_NOTIFY_COMMIT_ACK, blec.ATT_ERR_BAD_FORMAT, 0), ack
    s.wait_log(r"ota_ble: image extends past uploaded bytes", timeout=10, since_line=mark)
    st = blec.ota_status(s, CONN)
    assert (st.state, st.slot) == (blec.OTA_STATE_IDLE, blec.OTA_SLOT_FACTORY), st
    blec.wait_guest_time_delta(s, 1_000_000, timeout=60)
    assert_nothing_committed(s, boots)
    assert_token_never_printed(s, token)
