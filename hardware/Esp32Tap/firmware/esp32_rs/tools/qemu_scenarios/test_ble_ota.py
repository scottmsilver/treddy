"""Over-the-air update over BLE (`ble/ota_ble.rs`), on a real guest.

What has to be true, each shown on a real guest:

* an update is refused without the device's token: a BEGIN whose HMAC is
  not made with the key derived from the `otatok` token is refused, and a
  device with no token refuses BEGIN (its status read still works, other
  requests find no session, and an idle ABORT is acknowledged);
* nothing is written while the belt moves or a program runs: BEGIN is
  refused (a program paused at zero speed included), an upload in flight is
  DROPPED by the next window, and a COMMIT that would restart is refused; the
  belt is checked on the motor wire after each refusal, not before it;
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
  a reset. The token and K_ota are registered first (conftest.register_secret),
  so the teardown dump, crash logs and failure reports blank them.
* The lockout is shown without racing the host: `QT ota_lockout_seq` makes
  the third wrong BEGIN, a wrong one inside the lockout, optionally an
  ABORT, and a BEGIN with a MAC the guest computes from its own K_ota, back
  to back inside the guest through the GATT dispatcher. Which branch
  decided each BEGIN, with the guest clock and the deadline, is the test
  image's `QTOTAAUTH` line from `handle_begin`.

repro: env -C tools/qemu_scenarios python3 -m pytest test_ble_ota.py -q -n 4
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import secrets
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import blec  # noqa: E402
from blec import proto  # noqa: E402
from conftest import *  # noqa: F401,F403,E402
from conftest import register_secret, secret_byte_patterns  # noqa: E402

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
    token, key = provision(s)
    return s, key, token


def provision(s) -> tuple[bytes, bytes]:
    """Write a fresh random token into `otatok` and reset, so the production
    boot path reads it back. Both secrets are registered with the session
    first, so no diagnostic of it can show them. Returns (token, K_ota)."""
    token = secrets.token_bytes(32)
    key = proto.derive_ota_key(token)
    register_secret(s, token)
    register_secret(s, key)
    s.cmd_ok(f"QT ota_token {token.hex()}")
    mark = s.line_count()
    s.cmd("QT reboot")
    restarted(s, mark)
    s.wait_log(r"ota_ble: K_ota derived from otatok", timeout=30, since_line=mark)
    assert_secrets_never_printed(s)
    return token, key


def assert_secrets_never_printed(s) -> None:
    """Neither the token nor K_ota, in any form the session knows to look for
    (hex either case, spaced hex, raw bytes), is anywhere on the guest
    console. A plain `pytest.fail` with a constant message: an assertion
    would have pytest render its operands, the secret among them."""
    raw = s.raw0()
    if any(p.search(raw) for p in secret_byte_patterns(s)):
        pytest.fail("an OTA secret (the token or K_ota) reached the guest console", pytrace=False)


def running_image(bundle: Path) -> bytes:
    return (bundle / "esp32tap.bin").read_bytes()


def ack_of(ack) -> tuple[int, int, int]:
    return (ack.op_ack, ack.status, ack.received)


def assert_nothing_committed(s, boots_before: int) -> None:
    """The boot slot is still `factory` and the guest never restarted."""
    st = blec.ota_state(s)
    assert st["running"] == "factory" and st["boot"] == "factory", st
    assert blec.boots(s) == boots_before, "the guest restarted"


def test_every_route_refuses_without_the_token(qemu, _verified_test_bundle, record_property):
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
        assert [d["verdict"] for d in blec.ota_auth_decisions(s, CONN, mark)] == ["no_token"]
        s.wait_log(r"ota_ble: BEGIN refused — no otatok provisioned", timeout=10, since_line=mark)
    # ...and every other request finds no session to act on.
    window = image[: proto.OTA_WINDOW_SIZE]
    for payload in (proto.encode_ota_sync_window(0, proto.crc32_ieee(window)), proto.encode_ota_commit()):
        assert blec.ota_ctrl(s, CONN, payload) == (blec.ATT_ERR_NOT_OWNER, None), payload.hex()
    assert blec.gatt_write(s, CONN, blec.CHAR_OTA_DATA, b"\x00\x00" + window[:64]) == blec.ATT_ERR_NOT_OWNER

    # ABORT is the one request the firmware takes without a session: with no
    # owner, `write_ctrl` queues it for any peer and `handle_abort` acks it
    # OK (`ota_ble.rs`: `if st.owner_conn.is_some() && st.owner_conn !=
    # Some(conn_handle) { return ATT_ERR_NOT_OWNER; }`). On an idle board
    # with no token it is a no-op: no session, nothing written, no slot
    # selected, no restart, BEGIN still refused. Its only effects are the
    # ones `abort_handle` always has: the refusal code reads 0 again and the
    # nonce is re-rolled.
    before = blec.ota_status(s, CONN)
    idf = blec.ota_state(s)
    boots = blec.boots(s)
    mark = s.line_count()
    att, ack = blec.ota_ctrl(s, CONN, proto.encode_ota_abort())
    assert att == 0 and ack_of(ack) == (proto.OTA_NOTIFY_ABORT_ACK, 0, 0), ack
    st = blec.ota_status(s, CONN)
    assert (st.state, st.received, st.slot, st.confirmed) == (
        blec.OTA_STATE_IDLE,
        0,
        before.slot,
        before.confirmed,
    ), (before, st)
    assert st.refusal == 0, st
    assert blec.ota_state(s) == idf
    assert blec.boots(s) == boots
    for payload in (proto.encode_ota_sync_window(0, proto.crc32_ieee(window)), proto.encode_ota_commit()):
        assert blec.ota_ctrl(s, CONN, payload) == (blec.ATT_ERR_NOT_OWNER, None), payload.hex()
    assert blec.gatt_write(s, CONN, blec.CHAR_OTA_DATA, b"\x00\x00" + window[:64]) == blec.ATT_ERR_NOT_OWNER
    att, ack = blec.ota_begin(s, CONN, bytes(32), len(image), digest)
    assert att == 0 and ack_of(ack) == (proto.OTA_NOTIFY_BEGIN_ACK, blec.ATT_ERR_AUTH_REQUIRED, 0), ack
    s.wait_log(r"ota_ble: BEGIN refused — no otatok provisioned", timeout=10, since_line=mark)
    assert blec.log_line_since(s, r"ota_ble: (BEGIN accepted|boot partition selected)", mark) is None

    # Provisioned (and read back by the next boot through the production path).
    token, key = provision(s)

    other = proto.derive_ota_key(secrets.token_bytes(32))
    first = s.line_count()
    until = lockout_cycle(s, key, other, image, digest, abort_conn=None)
    # Three refusals, all three logged; the in-lockout ones are not.
    refusals = [ln for ln in s.lines()[first:] if "ota_ble: BEGIN refused — bad HMAC" in ln]
    assert len(refusals) == AUTH_MAX_FAILS, refusals
    # Once the guest clock is past the deadline, a valid BEGIN is accepted
    # (no race on this side: the test simply waits past it).
    accept_after(s, key, image, digest, until, record_property, "")
    # Another peer cannot abort an upload it does not own.
    assert blec.ota_ctrl(s, CONN + 1, proto.encode_ota_abort()) == (blec.ATT_ERR_NOT_OWNER, None)
    assert blec.ota_status(s, CONN).state == blec.OTA_STATE_RECEIVING
    att, ack = blec.ota_ctrl(s, CONN, proto.encode_ota_abort())
    assert att == 0 and ack_of(ack) == (proto.OTA_NOTIFY_ABORT_ACK, 0, 0), ack
    assert blec.ota_status(s, CONN).state == blec.OTA_STATE_IDLE

    # An unauthenticated ABORT during a lockout (no session exists, so any
    # peer's is accepted, as a no-op) re-rolls the nonce and must not lift
    # the lockout: a BEGIN right for the FRESH nonce is still refused.
    until = lockout_cycle(s, key, other, image, digest, abort_conn=CONN + 1)
    accept_after(s, key, image, digest, until, record_property, "_after_abort_cycle")
    att, ack = blec.ota_ctrl(s, CONN, proto.encode_ota_abort())
    assert att == 0 and ack_of(ack) == (proto.OTA_NOTIFY_ABORT_ACK, 0, 0), ack
    assert_secrets_never_printed(s)


def lockout_cycle(s, key: bytes, other: bytes, image: bytes, digest: bytes, abort_conn: int | None) -> int:
    """Lock BEGIN out and show the lockout holds, without racing the host.

    Two wrong MACs from the host (another token's key; the right key over a
    nonce the board already re-rolled), each refused, its OTA_CTRL state and
    refusal read back, its nonce re-rolled. Then, inside the guest
    (`QT ota_lockout_seq`), back to back: (a) the third wrong MAC (the right
    key binding another size), which sets the lockout; (b) the same wrong
    MAC again, which the lockout branch must decide BEFORE any MAC check
    (no oracle, no nonce re-roll, no new failure); (c) when `abort_conn` is
    given, that peer's ABORT, which re-rolls the nonce; (d) a BEGIN whose MAC
    the guest makes from its own K_ota over the nonce of that moment, which
    the lockout branch must refuse. Which branch decided each BEGIN is the
    test image's QTOTAAUTH. Returns the lockout deadline (guest clock)."""
    nonce = blec.ota_status(s, CONN).nonce
    stale = nonce  # re-rolled by the first refusal
    for what, mac_of in (
        ("another token", lambda n: proto.ota_begin_hmac(other, n, len(image), digest)),
        ("a stale nonce", lambda n: proto.ota_begin_hmac(key, stale, len(image), digest)),
    ):
        mark = s.line_count()
        att, ack = blec.ota_ctrl(s, CONN, proto.encode_ota_begin(len(image), digest, mac_of(nonce)))
        assert att == 0 and ack_of(ack) == (proto.OTA_NOTIFY_BEGIN_ACK, blec.ATT_ERR_AUTH_REQUIRED, 0), (what, ack)
        st = blec.ota_status(s, CONN)
        assert (st.state, st.refusal) == (blec.OTA_STATE_IDLE, blec.ATT_ERR_AUTH_REQUIRED), (what, st)
        assert st.nonce != nonce, f"{what}: the refusal did not re-roll the nonce"
        assert [d["verdict"] for d in blec.ota_auth_decisions(s, CONN, mark)] == ["bad_mac"], what
        nonce = st.nonce

    mark = s.line_count()
    another_size = proto.ota_begin_hmac(key, nonce, len(image) + 1, digest)
    atts = blec.ota_lockout_seq(s, CONN, abort_conn, len(image), digest, another_size)
    assert atts == [0, 0, 0 if abort_conn is not None else 255, 0], atts
    decided = blec.ota_auth_decisions(s, CONN, mark)
    assert [d["verdict"] for d in decided] == ["bad_mac", "lockout", "lockout"], decided
    lock, in_lock, valid = decided
    until = lock["t_us"] + AUTH_LOCKOUT_US
    assert lock["until"] == until, lock
    for d in (in_lock, valid):
        assert d["until"] == until and d["t_us"] < until, d
    acks = blec.ota_acks_since(s, mark)
    want = [(proto.OTA_NOTIFY_BEGIN_ACK, blec.ATT_ERR_AUTH_REQUIRED, 0)] * 2
    if abort_conn is not None:
        want.append((proto.OTA_NOTIFY_ABORT_ACK, 0, 0))
    want.append((proto.OTA_NOTIFY_BEGIN_ACK, blec.ATT_ERR_AUTH_REQUIRED, 0))
    assert [ack_of(a) for _, a in acks] == want, acks
    nonces = [blec.ota_ack_nonce(s, i) for i, _ in acks]
    assert nonces[0] != nonce, "the third refusal did not re-roll the nonce"
    assert nonces[1] == nonces[0], "a lockout refusal re-rolled the nonce"
    if abort_conn is not None:
        assert nonces[2] != nonces[1], "the ABORT did not re-roll the nonce"
    assert nonces[-1] == nonces[-2], "a lockout refusal re-rolled the nonce"
    st = blec.ota_status(s, CONN)
    assert (st.state, st.refusal, st.nonce) == (blec.OTA_STATE_IDLE, blec.ATT_ERR_AUTH_REQUIRED, nonces[-1]), st
    return until


def accept_after(s, key: bytes, image: bytes, digest: bytes, until: int, record_property, tag: str) -> None:
    """Wait (guest clock) past `until`, then a valid BEGIN is decided after
    it, authenticated and accepted."""
    blec.wait_guest_time_delta(s, max(0, until - s.state()["t_us"]) + 200_000, timeout=120)
    mark = s.line_count()
    att, ack = blec.ota_begin(s, CONN, key, len(image), digest)
    [d] = blec.ota_auth_decisions(s, CONN, mark)
    assert d["verdict"] == "authenticated" and d["t_us"] >= until, d
    record_property(f"accepted_after_deadline_us{tag}", d["t_us"] - until)
    assert att == 0 and ack_of(ack) == (proto.OTA_NOTIFY_BEGIN_ACK, 0, 0), ack
    st = blec.ota_status(s, CONN)
    assert (st.state, st.refusal, st.received) == (blec.OTA_STATE_RECEIVING, 0, 0), st
    s.wait_log(rf"ota_ble: BEGIN accepted \({len(image)} B\)", timeout=10, since_line=mark)


def hmph_tokens(wire: bytes) -> list[bytes]:
    """Every `[hmph:...]` value on `wire`, in order."""
    return re.findall(rb"\[hmph:([0-9A-F]+)\]", wire)


def assert_belt_held(s, what: str, speed_tenths: int, mode: str = "EMULATING", relay: int = 1) -> None:
    """After a refusal, with a FRESH motor-wire offset taken once the refusal
    had been answered: at least two speed frames sent after it, every one of
    them commanding `speed_tenths`, and the relay, mode and commanded speed
    read after them. Nothing the wire carried while the request was pending
    counts."""
    want = f"{speed_tenths * 10:X}".encode()  # hmph = mph x 100, in hex
    needle = b"[hmph:" + want + b"]"
    tx = len(s.tx_bytes())
    blec.wire_wait(s, CONN, needle, offset=tx)
    blec.wire_wait(s, CONN, needle, offset=s.tx_bytes().index(needle, tx) + len(needle))
    sent = hmph_tokens(s.tx_bytes()[tx:])
    assert len(sent) >= 2 and set(sent) == {want}, f"{what}: the motor wire after the refusal: {sent}"
    hw = s.state()
    assert (hw["mode"], hw["relay"], hw["speed"]) == (mode, relay, speed_tenths), (what, hw)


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
    att, ack = blec.ota_send_window(s, CONN, factory, image, proto.OTA_WINDOW_SIZE)
    assert att == 0 and ack_of(ack) == (proto.OTA_NOTIFY_SYNC_ACK, blec.ATT_ERR_BUSY, 0), ack
    st = blec.ota_status(s, CONN)
    assert (st.state, st.refusal, st.received) == (blec.OTA_STATE_IDLE, blec.ATT_ERR_BUSY, 0), st
    s.wait_log(r"ota_ble: upload aborted — belt/program became active", timeout=10, since_line=mark)
    # The refusal left the belt as it was.
    assert_belt_held(s, "after the dropped upload", 30)
    assert_nothing_committed(s, boots)
    # The session is gone: the next window has nothing to land in.
    assert blec.gatt_write(s, CONN, blec.CHAR_OTA_DATA, b"\x00\x00" + image[:64]) == blec.ATT_ERR_NOT_OWNER

    # BEGIN is refused while the belt moves, past a valid MAC.
    blec.beat(s, CONN)
    att, ack = blec.ota_begin(s, CONN, key, len(image), digest)
    assert att == 0 and ack_of(ack) == (proto.OTA_NOTIFY_BEGIN_ACK, blec.ATT_ERR_BUSY, 0), ack
    st = blec.ota_status(s, CONN)
    assert (st.state, st.refusal) == (blec.OTA_STATE_IDLE, blec.ATT_ERR_BUSY), st
    assert_belt_held(s, "after the refused BEGIN", 30)
    # ... and there is no session for a COMMIT.
    assert blec.ota_ctrl(s, CONN, proto.encode_ota_commit()) == (blec.ATT_ERR_NOT_OWNER, None)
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
    att, ack = blec.ota_ctrl(s, CONN, proto.encode_ota_commit())
    assert att == 0 and ack_of(ack) == (proto.OTA_NOTIFY_COMMIT_ACK, blec.ATT_ERR_BUSY, len(image)), ack
    st = blec.ota_status(s, CONN)
    assert (st.state, st.refusal) == (blec.OTA_STATE_RECEIVING, blec.ATT_ERR_BUSY), st
    assert_belt_held(s, "after the refused moving COMMIT", 30)
    assert_nothing_committed(s, boots)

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
    assert_belt_held(s, "after the refused relay-held COMMIT", 0)
    blec.beat(s, CONN)
    blec.wait_guest_time_delta(s, 1_000_000, timeout=60)
    assert_nothing_committed(s, boots)
    assert blec.log_line_since(s, r"ota_ble: boot partition selected", mark) is None
    hw = s.state()
    assert (hw["mode"], hw["relay"]) == ("EMULATING", 1), hw

    assert blec.stop_op(s, CONN, blec.OP_PROXY_HANDBACK) == 0
    att, ack = blec.ota_ctrl(s, CONN, proto.encode_ota_abort())
    assert att == 0 and ack_of(ack) == (proto.OTA_NOTIFY_ABORT_ACK, 0, 0), ack


def test_a_paused_program_refuses_begin_at_zero_speed(qemu, _verified_test_bundle):
    """`busy_locked`'s program predicate on its own. A paused program is
    still running (`ProgramState::running`) but holds the belt at zero, so
    neither speed predicate holds; BEGIN must be refused all the same, and
    accepted once the program has stopped, nothing else changed."""
    s, key, _ = provisioned(qemu)
    blec.arm(s)
    image = running_image(_verified_test_bundle)
    digest = hashlib.sha256(image).digest()
    boots = blec.boots(s)

    blec.beat(s, CONN)
    blec.stage_and_start_program(s, CONN, b"OtaGuard", [(600, 20, 0, b"Walk")])
    blec.wait_driving(s, CONN, 20, "the program driving 2.0 mph")
    assert blec.stop_op(s, CONN, blec.OP_PAUSE) == 0
    blec.wait_driving(s, CONN, 0, "the paused program held at zero")

    # The precondition, from what the controller and the program say, not
    # from ota_ble: running and paused, nothing commanded, nothing observed
    # on the bus, and only zero-speed frames on the motor wire.
    f = blec.frame(s, CONN)
    want = blec.FLAG_RUNNING | blec.FLAG_PAUSED
    assert f["flags"] & want == want, f
    # `bus_speed_tenths` -1: `bus::observed()` is None (no motor reply heard),
    # so `busy_locked`'s bus predicate cannot hold; 0 would do as well.
    assert f["emu_speed_tenths"] == 0 and f["bus_speed_tenths"] in (-1, 0), f
    p = blec.read_prog(s, CONN, 1)
    assert p["running"] is True and p["paused"] is True, p
    assert_belt_held(s, "the paused program", 0)

    att, ack = blec.ota_begin(s, CONN, key, len(image), digest)
    assert att == 0 and ack_of(ack) == (proto.OTA_NOTIFY_BEGIN_ACK, blec.ATT_ERR_BUSY, 0), ack
    st = blec.ota_status(s, CONN)
    assert (st.state, st.refusal, st.received) == (blec.OTA_STATE_IDLE, blec.ATT_ERR_BUSY, 0), st
    assert_belt_held(s, "after the BEGIN refused for the program", 0)
    f = blec.frame(s, CONN)
    assert f["flags"] & want == want, f
    assert blec.ota_ctrl(s, CONN, proto.encode_ota_commit()) == (blec.ATT_ERR_NOT_OWNER, None)
    assert_nothing_committed(s, boots)

    # The control: the program stopped, everything else as it was (zero
    # speed, nothing on the bus), the same BEGIN is accepted.
    assert blec.stop_op(s, CONN, blec.OP_STOP) == 0
    blec.wait_beating(s, CONN, lambda: not blec.frame(s, CONN)["flags"] & blec.FLAG_RUNNING, "the program stopped")
    f = blec.frame(s, CONN)
    assert f["emu_speed_tenths"] == 0 and f["bus_speed_tenths"] in (-1, 0), f
    assert s.state()["speed"] == 0
    att, ack = blec.ota_begin(s, CONN, key, len(image), digest)
    assert att == 0 and ack_of(ack) == (proto.OTA_NOTIFY_BEGIN_ACK, 0, 0), ack
    att, ack = blec.ota_ctrl(s, CONN, proto.encode_ota_abort())
    assert att == 0 and ack_of(ack) == (proto.OTA_NOTIFY_ABORT_ACK, 0, 0), ack
    assert_nothing_committed(s, boots)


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
    assert blec.read_log_json(s, CONN, req_id=77)["build"]["elf"] == image.build
    assert (st["running"], st["boot"], st["ota0"]) == ("ota_0", "ota_0", "valid"), st
    s.wait_log(rf"ota_ble: BEGIN accepted \({len(image.data)} B\)", timeout=10, since_line=mark)
    s.wait_log(r"ota_ble: boot partition selected; restarting", timeout=10, since_line=mark)
    s.wait_log(r"ota_ble: confirmed running slot 0", timeout=10, since_line=mark)
    assert_secrets_never_printed(s)


def ota_deploy_image(factory: bytes):
    """`factory` under a new build id, parsed by the tool."""
    return blec.ble_ota_deploy.parse_image(blec.with_new_build_id(factory))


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
    assert_secrets_never_printed(s)
