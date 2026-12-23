"""Tests for treddy_ble_proto.py, ble_wifi_bridge.py, and ble_ota_deploy.py.

Covers:
  1. TRDY-GATT v1 & TRDY-BRIDGE v1 codec and crypto vectors (CRC32, CRC16-CCITT
     nonzero, K_ota derivation, HMAC-SHA256, 44 B STATE_NOTIFY, CMD_STOP_PAUSE,
     CMD_CONTROL, BULK_STREAM, 24 B OTA_CTRL, OTA_DATA, TRDY-BRIDGE frames).
  2. Mock-BLE WebSocket bridge end-to-end: /health, Ping/Pong, Read/Write,
     notification forwarding, ATT error mapping, P0 CMD_STOP_PAUSE preemption
     over queued P2 ops, and the critical no-synthetic-heartbeat / AppDeadman
     pass-through invariant on WebSocket disconnect.
  3. 4 KB-window BLE OTA deploy end-to-end over the WebSocket bridge: safety
     refusals, HMAC rejection (0x88 AUTH_REQUIRED) with zero token leakage,
     and full multi-window upload + CRC32 SYNC_WINDOW + 0x82 notify ack +
     COMMIT + simulated reboot reconnect & confirmed == 1.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import hmac
import http.client
import json
import struct
import sys
from pathlib import Path

import pytest
import websockets

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import ble_ota_deploy as ble_ota  # noqa: E402
import ble_wifi_bridge as bridge_mod  # noqa: E402
import treddy_ble_proto as proto  # noqa: E402


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def make_valid_app_image(elf_sha: bytes = b"\x22" * 32, extra_len: int = 9000, extra: bytes = b"") -> bytes:
    """Build a valid ESP32 app image (> 4 KB by default so multiple OTA windows are exercised)."""
    desc = (
        struct.pack("<IIII", ble_ota.APP_DESC_MAGIC, 0, 0, 0)
        + b"2.0".ljust(32, b"\0")
        + b"esp32tap".ljust(32, b"\0")
        + b"\0" * 16
        + b"\0" * 16
        + b"v5.5".ljust(32, b"\0")
        + elf_sha
        + b"\0" * 64
    )
    pad = extra if extra else bytes((i * 37 + 13) & 0xFF for i in range(extra_len))
    seg = desc + pad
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


async def recv_until_type(ws, target_type: int, timeout: float = 3.0) -> proto.BridgeFrame:
    """Receive bridge frames until one matches `target_type`."""
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        remaining = deadline - asyncio.get_running_loop().time()
        assert remaining > 0, f"timed out waiting for frame type 0x{target_type:02X}"
        raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
        frame = proto.decode_bridge_frame(bytes(raw))
        if frame.msg_type == target_type:
            return frame


# ---------------------------------------------------------------------------
# 1. Codec & Crypto Vectors (treddy_ble_proto.py)
# ---------------------------------------------------------------------------


def test_uuids_and_char_id_mapping():
    assert proto.SERVICE_UUID == "74726564-6479-4001-8000-00805f9b34fb"
    assert len(proto.CHAR_ID_TO_UUID) == 6
    for cid, uuid in proto.CHAR_ID_TO_UUID.items():
        assert proto.UUID_TO_CHAR_ID[uuid] == cid
    assert proto.CHAR_ID_TO_UUID[1] == "74726564-6479-4002-8000-00805f9b34fb"
    assert proto.CHAR_ID_TO_UUID[6] == "74726564-6479-4007-8000-00805f9b34fb"


def test_crc32_and_crc16_ccitt_standard_vectors():
    assert proto.crc32_ieee(b"123456789") == 0xCBF43926
    assert proto.crc16_ccitt_nonzero(b"123456789") == 0x29B1
    # Verify non-zero invariant: append the CRC16 big-endian bytes of any payload to yield raw 0 -> mapped to 1
    msg = b"treddy"
    raw_crc = proto.crc16_ccitt_nonzero(msg)
    zero_input = msg + struct.pack(">H", raw_crc)
    assert proto.crc16_ccitt_nonzero(zero_input) == 1


def test_ota_key_derivation_and_hmac_vectors():
    raw_token = bytes(range(32))
    k_ota = proto.derive_ota_key(raw_token)
    assert k_ota == hashlib.sha256(b"treddy-ble-ota-v1" + raw_token).digest()

    nonce = bytes(range(16, 32))
    total_size = 0x00123456
    img_sha = hashlib.sha256(b"firmware-image").digest()
    mac = proto.ota_begin_hmac(k_ota, nonce, total_size, img_sha)
    expected = hmac.new(k_ota, nonce + struct.pack("<I", total_size) + img_sha, hashlib.sha256).digest()
    assert mac == expected

    ctrl_mac = proto.ctrl_auth_hmac(k_ota, nonce)
    assert ctrl_mac == hmac.new(k_ota, nonce + b"treddy-ctrl-v1", hashlib.sha256).digest()

    with pytest.raises(ValueError):
        proto.derive_ota_key(b"short")
    with pytest.raises(ValueError):
        proto.ota_begin_hmac(k_ota, b"short", 10, img_sha)


def test_state_notify_44b_exact_wire_layout():
    sf = proto.StateFrame(
        mode=1,
        flags=proto.FLAG_RELAY | proto.FLAG_TREAD_OK | proto.FLAG_RUNNING | proto.FLAG_HRM_CONNECTED,
        state_seq=0x1234,
        last_cmd_seq_ack=0x56,
        motor_err=0x00,
        emu_spd=65,
        emu_inc=-4,
        bus_spd=-1,
        bus_inc=12,
        hr_bpm=148,
        cur_iv=3,
        iv_elap=420,
        tot_elap=1234,
        tot_dur=3600,
        sess_elap=1240,
        dist_mm=2_500_000,
        vert_tenths=850,
        cals=310,
        prog_crc16=0xBEEF,
    )
    raw = sf.encode()
    assert len(raw) == 44
    assert raw[0:2] == b"TS"
    assert raw[2] == 1
    assert raw[3] == 1
    assert struct.unpack_from("<H", raw, 4)[0] == sf.flags
    assert struct.unpack_from("<H", raw, 10)[0] == 65
    assert struct.unpack_from("<h", raw, 12)[0] == -4
    assert struct.unpack_from("<h", raw, 14)[0] == -1
    assert struct.unpack_from("<H", raw, 42)[0] == 0xBEEF

    decoded = proto.decode_state_notify(raw)
    assert decoded == sf
    assert decoded.relay and decoded.tread_ok and decoded.running and decoded.hrm_connected
    assert not decoded.paused and not decoded.fault

    with pytest.raises(ValueError):
        proto.decode_state_notify(b"XX" + raw[2:])
    with pytest.raises(ValueError):
        proto.decode_state_notify(raw[:-1])


def test_cmd_stop_pause_control_bulk_ota_and_bridge_codecs():
    # CMD_STOP_PAUSE
    sp = proto.encode_stop_pause(7, proto.STOP_OP_EMERGENCY_STOP)
    assert sp == b"\x07\x02"
    assert proto.decode_stop_pause(sp) == proto.StopPauseCmd(seq=7, op=proto.STOP_OP_EMERGENCY_STOP)

    # CMD_CONTROL
    assert proto.decode_control_cmd(proto.encode_ctrl_heartbeat(9)) == {"seq": 9, "op": 1, "name": "Heartbeat"}
    assert proto.decode_control_cmd(proto.encode_ctrl_set_speed(10, 55))["speed_tenths"] == 55
    assert proto.decode_control_cmd(proto.encode_ctrl_set_incline(11, -6))["incline_half"] == -6
    assert proto.decode_control_cmd(proto.encode_ctrl_set_emulate(12, True))["enabled"] is True
    um = proto.decode_control_cmd(proto.encode_ctrl_set_user_metrics(13, 175, 20, True))
    assert (um["weight_lbs"], um["vest_lbs"], um["ftms_override_allowed"]) == (175, 20, True)
    qs = proto.decode_control_cmd(proto.encode_ctrl_quick_start(14, 40, 2, 30, 160, 0))
    assert (qs["speed_tenths"], qs["incline_half"], qs["duration_min"]) == (40, 2, 30)

    intervals = [
        proto.PackedInterval(duration_s=300, speed_tenths=35, incline_half=2, name="Warmup"),
        proto.PackedInterval(duration_s=600, speed_tenths=65, incline_half=6, name="Tempo"),
    ]
    c32 = proto.program_crc32("Hill Tempo", False, intervals)
    c16 = proto.program_crc16("Hill Tempo", False, intervals)
    assert c16 != 0
    pb = proto.decode_control_cmd(proto.encode_ctrl_prog_begin(15, 2, False, c32, 165, 0, "Hill Tempo"))
    assert pb["crc32"] == c32 and pb["prog_name"] == "Hill Tempo"
    pc = proto.decode_control_cmd(proto.encode_ctrl_prog_chunk(16, 0, intervals))
    assert pc["intervals"] == intervals
    assert proto.decode_control_cmd(proto.encode_ctrl_prog_commit(17, proto.PROG_COMMIT_LOAD_AND_START))["action"] == 1
    assert proto.decode_control_cmd(proto.encode_ctrl_interval_op(18, proto.IV_OP_EXTEND, 60))["delta_s"] == 60
    assert proto.decode_control_cmd(proto.encode_ctrl_hrm_op(19, proto.HRM_OP_SELECT, b"\x01\x02"))["addr"] == b"\x01\x02"
    assert proto.decode_control_cmd(proto.encode_ctrl_ack_run(20, 42))["run_seq"] == 42
    assert proto.decode_control_cmd(proto.encode_ctrl_auth_session(21, b"\xaa" * 32))["hmac"] == b"\xaa" * 32

    # BULK_STREAM
    breq = proto.encode_bulk_request(5, proto.BULK_KIND_PROG_JSON, 0)
    assert proto.decode_bulk_request(breq) == proto.BulkRequest(req_id=5, kind=2, arg=0)
    bchk = proto.encode_bulk_chunk(5, 0, True, b'{"ok":true}')
    dec_chk = proto.decode_bulk_chunk(bchk)
    assert dec_chk.eof and dec_chk.payload == b'{"ok":true}'

    # OTA_CTRL (24 B) & OTA_DATA
    nonce = bytes(range(16))
    ota_st = proto.OtaCtrlStatus(state=0, refusal=0, slot=1, confirmed=1, received=0, nonce=nonce)
    ota_raw = ota_st.encode()
    assert len(ota_raw) == 24
    assert proto.OtaCtrlStatus.decode(ota_raw) == ota_st

    b_cmd = proto.encode_ota_begin(8192, b"\x11" * 32, b"\x22" * 32)
    assert proto.decode_ota_ctrl_cmd(b_cmd)["total_size"] == 8192
    s_cmd = proto.encode_ota_sync_window(4096, 0xDEADBEEF)
    assert proto.decode_ota_ctrl_cmd(s_cmd)["window_crc32"] == 0xDEADBEEF
    assert proto.decode_ota_ctrl_cmd(proto.encode_ota_commit())["name"] == "COMMIT"
    assert proto.decode_ota_ctrl_cmd(proto.encode_ota_abort())["name"] == "ABORT"
    begin_ack = proto.decode_ota_ack(proto.encode_ota_ack(proto.OTA_NOTIFY_BEGIN_ACK, 0x00, 0))
    assert begin_ack == proto.OtaCtrlAck(op_ack=0x81, status=0x00, received=0)
    ack = proto.decode_ota_sync_ack(proto.encode_ota_sync_ack(0x00, 4096))
    assert ack == proto.OtaSyncAck(op_ack=0x82, status=0x00, received=4096)
    commit_ack = proto.decode_ota_ack(proto.encode_ota_ack(proto.OTA_NOTIFY_COMMIT_ACK, proto.ATT_REFUSED, 8192))
    assert commit_ack == proto.OtaCtrlAck(op_ack=0x83, status=proto.ATT_REFUSED, received=8192)
    dc = proto.decode_ota_data_chunk(proto.encode_ota_data_chunk(240, b"\x55" * 240))
    assert dc.win_rel_offset == 240 and len(dc.data) == 240

    # TRDY-BRIDGE v1 frames
    bf = proto.decode_bridge_frame(proto.encode_bridge_write_rsp(0x1234, proto.CHAR_CMD_STOP_PAUSE, b"\x01\x02"))
    assert (bf.msg_type, bf.req_id, bf.arg, bf.payload) == (0x01, 0x1234, 1, b"\x01\x02")
    nf = proto.decode_bridge_frame(proto.encode_bridge_notify(proto.CHAR_STATE_NOTIFY, b"abc"))
    assert (nf.msg_type, nf.req_id, nf.arg, nf.payload) == (0x90, 0, 3, b"abc")
    lf = proto.decode_bridge_frame(proto.encode_bridge_link_state(True))
    assert (lf.msg_type, lf.req_id, lf.arg) == (0x91, 0, 1)


def test_extract_att_status_mapping():
    assert bridge_mod.extract_att_status(bridge_mod.BleAttError(proto.ATT_INHIBITED)) == proto.ATT_INHIBITED
    assert bridge_mod.extract_att_status(RuntimeError("BleakDBusError: ATT error 0x87")) == proto.ATT_CONSOLE_HAS_BELT
    assert bridge_mod.extract_att_status(RuntimeError("org.bluez.Error.Failed: auth_required")) == proto.ATT_AUTH_REQUIRED
    assert bridge_mod.extract_att_status(RuntimeError("Device is not connected")) == proto.ATT_BLE_DISCONNECTED
    assert bridge_mod.extract_att_status(RuntimeError("unknown transport failure")) == proto.ATT_BRIDGE_ERROR


# ---------------------------------------------------------------------------
# 2. Mock-BLE WebSocket Bridge End-to-End Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bridge_health_ping_read_notify_and_att_error():
    backend = bridge_mod.MockBleBackend()
    bridge = bridge_mod.BleWifiBridge(backend=backend, bind="127.0.0.1", port=0)
    await bridge.start()
    try:
        port = bridge.bound_port

        # HTTP /health check
        def _fetch_health() -> tuple[int, dict]:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            conn.request("GET", "/health")
            resp = conn.getresponse()
            body = json.loads(resp.read().decode("utf-8"))
            conn.close()
            return resp.status, body

        st, health = await asyncio.to_thread(_fetch_health)
        assert st == 200
        assert health["ok"] is True and health["ble_connected"] is True

        url = f"ws://127.0.0.1:{port}/treddy-ble-bridge"
        async with websockets.connect(url) as ws:
            # Initial link state push (0x91)
            link = proto.decode_bridge_frame(bytes(await asyncio.wait_for(ws.recv(), timeout=2.0)))
            assert (link.msg_type, link.arg) == (proto.BRIDGE_ASYNC_LINK, 1)

            # Ping -> Pong
            await ws.send(proto.encode_bridge_ping(77))
            pong = await recv_until_type(ws, proto.BRIDGE_RSP_PONG)
            assert (pong.req_id, pong.arg) == (77, 1)

            # Read STATE_NOTIFY (44 B)
            await ws.send(proto.encode_bridge_read(78, proto.CHAR_STATE_NOTIFY))
            rd = await recv_until_type(ws, proto.BRIDGE_RSP_READ)
            assert rd.req_id == 78 and rd.arg == proto.ATT_OK
            sf = proto.decode_state_notify(rd.payload)
            assert sf.tread_ok

            # BULK_STREAM write -> triggers 0x90 notify + 0x81 reply
            await ws.send(
                proto.encode_bridge_write_rsp(
                    79,
                    proto.CHAR_BULK_STREAM,
                    proto.encode_bulk_request(3, proto.BULK_KIND_PROG_JSON, 0),
                )
            )
            frames = {}
            for _ in range(2):
                f = proto.decode_bridge_frame(bytes(await asyncio.wait_for(ws.recv(), timeout=2.0)))
                frames[f.msg_type] = f
            assert frames[proto.BRIDGE_RSP_WRITE_RSP].arg == proto.ATT_OK
            assert frames[proto.BRIDGE_ASYNC_NOTIFY].arg == proto.CHAR_BULK_STREAM
            chk = proto.decode_bulk_chunk(frames[proto.BRIDGE_ASYNC_NOTIFY].payload)
            assert chk.req_id == 3 and chk.eof

            # Forced ATT error (0x82 INHIBITED) mapped cleanly into 0x81 status byte
            backend.forced_errors[proto.CHAR_CMD_CONTROL] = proto.ATT_INHIBITED
            await ws.send(
                proto.encode_bridge_write_rsp(80, proto.CHAR_CMD_CONTROL, proto.encode_ctrl_set_speed(1, 30))
            )
            err_rsp = await recv_until_type(ws, proto.BRIDGE_RSP_WRITE_RSP)
            assert err_rsp.req_id == 80 and err_rsp.arg == proto.ATT_INHIBITED
    finally:
        await bridge.stop()


@pytest.mark.asyncio
async def test_bridge_p0_stop_preempts_queued_p2_writes():
    # Make BULK_STREAM (P2) slow enough that multiple P2 ops sit in the queue while P0 arrives.
    backend = bridge_mod.MockBleBackend(char_delays={proto.CHAR_BULK_STREAM: 0.06})
    bridge = bridge_mod.BleWifiBridge(backend=backend, bind="127.0.0.1", port=0)
    await bridge.start()
    try:
        url = f"ws://127.0.0.1:{bridge.bound_port}/"
        async with websockets.connect(url) as ws:
            # Consume initial 0x91 link frame
            await asyncio.wait_for(ws.recv(), timeout=2.0)

            # Enqueue 3 P2 BULK_STREAM writes back-to-back
            for i in range(1, 4):
                await ws.send(
                    proto.encode_bridge_write_rsp(
                        100 + i,
                        proto.CHAR_BULK_STREAM,
                        proto.encode_bulk_request(i, proto.BULK_KIND_LOG_JSON, i),
                    )
                )
            # Let op #1 start executing in the worker, while #2 and #3 remain queued
            await asyncio.sleep(0.015)

            # Now send P0 CMD_STOP_PAUSE(EmergencyStop)
            await ws.send(
                proto.encode_bridge_write_rsp(
                    200,
                    proto.CHAR_CMD_STOP_PAUSE,
                    proto.encode_stop_pause(9, proto.STOP_OP_EMERGENCY_STOP),
                )
            )

            # Drain all 4 write replies (ignoring 0x90 notifies)
            replies: list[int] = []
            while len(replies) < 4:
                f = proto.decode_bridge_frame(bytes(await asyncio.wait_for(ws.recv(), timeout=3.0)))
                if f.msg_type == proto.BRIDGE_RSP_WRITE_RSP:
                    replies.append(f.req_id)

            # P0 (req_id=200) must preempt queued P2 ops (#102, #103) and finish right after #101!
            assert replies[0] == 101
            assert replies[1] == 200
            assert set(replies[2:]) == {102, 103}

            char_order = [cid for _, cid, _, _ in backend.write_log]
            assert char_order[0] == proto.CHAR_BULK_STREAM
            assert char_order[1] == proto.CHAR_CMD_STOP_PAUSE
    finally:
        await bridge.stop()


@pytest.mark.asyncio
async def test_bridge_never_synthesizes_heartbeat_and_trips_deadman_on_disconnect():
    """CRITICAL SAFETY INVARIANT: bridge never synthesizes Heartbeat; WS disconnect trips AppDeadman."""
    backend = bridge_mod.MockBleBackend(
        deadman_timeout_s=0.15,
        char_delays={proto.CHAR_BULK_STREAM: 0.05},
    )
    bridge = bridge_mod.BleWifiBridge(backend=backend, bind="127.0.0.1", port=0)
    await bridge.start()
    try:
        url = f"ws://127.0.0.1:{bridge.bound_port}/treddy-ble-bridge"
        async with websockets.connect(url) as ws:
            await asyncio.wait_for(ws.recv(), timeout=2.0)

            # Start belt moving (3.5 mph) + send exactly 1 client Heartbeat
            await ws.send(proto.encode_bridge_write_rsp(1, proto.CHAR_CMD_CONTROL, proto.encode_ctrl_set_speed(1, 35)))
            rsp1 = await recv_until_type(ws, proto.BRIDGE_RSP_WRITE_RSP)
            assert rsp1.arg == proto.ATT_OK
            assert backend.state.emu_spd == 35

            await ws.send(proto.encode_bridge_write_rsp(2, proto.CHAR_CMD_CONTROL, proto.encode_ctrl_heartbeat(2)))
            rsp2 = await recv_until_type(ws, proto.BRIDGE_RSP_WRITE_RSP)
            assert rsp2.arg == proto.ATT_OK
            assert backend.heartbeat_count == 1

            # Enqueue several slow P2 writes right before abruptly closing the WS
            for i in range(10, 15):
                await ws.send(
                    proto.encode_bridge_write_rsp(
                        i,
                        proto.CHAR_BULK_STREAM,
                        proto.encode_bulk_request(i, proto.BULK_KIND_LOG_JSON, 0),
                    )
                )
        # WebSocket is now closed. Wait past deadman_timeout_s (0.15 s).
        await asyncio.sleep(0.30)

        # Bridge MUST NOT have synthesized any Heartbeat writes!
        assert backend.heartbeat_count == 1
        assert backend.deadman_tripped is True
        assert backend.state.emu_spd == 0
        assert backend.state.paused is True
        # Queued P2 writes from the disconnected client must have been cancelled (at most 1 already in flight).
        bulk_writes = [w for w in backend.write_log if w[1] == proto.CHAR_BULK_STREAM]
        assert len(bulk_writes) <= 1
    finally:
        await bridge.stop()


def test_keepalive_log_records_gaps_delays_refusals_and_a_minute_summary(caplog):
    t = [100.0]
    ka = bridge_mod.KeepAliveLog(clock=lambda: t[0])
    caplog.set_level("INFO", logger="ble_wifi_bridge")

    ka.arrived(7)
    t[0] += 1.0
    ka.arrived(7)
    ka.delivered(7, queued_s=0.01, write_s=0.05, status=proto.ATT_OK, queue_depth=0)
    assert not [r for r in caplog.records if r.levelname == "WARNING"]

    t[0] += 4.2  # 2026-12-17: the board's deadman ran out about here
    ka.arrived(7)
    ka.delivered(7, queued_s=1.3, write_s=0.2, status=proto.ATT_OK, queue_depth=3)
    ka.delivered(7, queued_s=0.0, write_s=0.02, status=0x83, queue_depth=0)
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert warnings == [
        "client #7 keep-alive gap 4.2s: nothing arrived from the client",
        "client #7 keep-alive took 1500ms to reach the board (queued 1300ms with 3 ops waiting, BLE write 200ms)",
        "client #7 keep-alive refused by the board: status 0x83",
    ]

    t[0] += 60.0
    ka.arrived(7)
    infos = [r.getMessage() for r in caplog.records if r.levelname == "INFO"]
    assert infos == [
        "client #7 keep-alive last 65s: 4 arrived, max gap 60.0s, max delay to board 1500ms, 1 refused"
    ]


@pytest.mark.asyncio
async def test_bridge_logs_keepalive_gap_and_slow_delivery(caplog):
    backend = bridge_mod.MockBleBackend(char_delays={proto.CHAR_CMD_CONTROL: 0.08})
    bridge = bridge_mod.BleWifiBridge(backend=backend, bind="127.0.0.1", port=0)
    bridge.keepalive = bridge_mod.KeepAliveLog(gap_warn_s=0.15, slow_warn_s=0.05)
    caplog.set_level("INFO", logger="ble_wifi_bridge")
    await bridge.start()
    try:
        async with websockets.connect(f"ws://127.0.0.1:{bridge.bound_port}/treddy-ble-bridge") as ws:
            await asyncio.wait_for(ws.recv(), timeout=2.0)
            await ws.send(proto.encode_bridge_write_rsp(1, proto.CHAR_CMD_CONTROL, proto.encode_ctrl_heartbeat(1)))
            await recv_until_type(ws, proto.BRIDGE_RSP_WRITE_RSP)
            await asyncio.sleep(0.2)
            await ws.send(proto.encode_bridge_write_rsp(2, proto.CHAR_CMD_CONTROL, proto.encode_ctrl_heartbeat(2)))
            await recv_until_type(ws, proto.BRIDGE_RSP_WRITE_RSP)
            # Speed changes are not keep-alives and are not timed as one.
            await ws.send(proto.encode_bridge_write_rsp(3, proto.CHAR_CMD_CONTROL, proto.encode_ctrl_set_speed(3, 20)))
            await recv_until_type(ws, proto.BRIDGE_RSP_WRITE_RSP)
    finally:
        await bridge.stop()
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert sum("keep-alive gap" in w for w in warnings) == 1
    assert sum("to reach the board" in w for w in warnings) == 2


# ---------------------------------------------------------------------------
# 3. BLE OTA Deploy End-to-End Tests (4 KB Windows + HMAC Rejection)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ble_ota_deploy_4kb_windows_and_reconnect_confirm():
    token_hex = "ab" * 32
    raw_token = bytes.fromhex(token_hex)
    img_bytes = make_valid_app_image(elf_sha=b"\x33" * 32, extra_len=9500)
    assert len(img_bytes) > 2 * proto.OTA_WINDOW_SIZE  # 3 windows: 4096 + 4096 + partial
    image = ble_ota.parse_image(img_bytes)

    backend = bridge_mod.MockBleBackend(raw_ota_token=raw_token, reboot_delay_s=0.05)
    bridge = bridge_mod.BleWifiBridge(backend=backend, bind="127.0.0.1", port=0)
    await bridge.start()
    try:
        transport = ble_ota.BridgeOtaTransport(f"ws://127.0.0.1:{bridge.bound_port}/treddy-ble-bridge")
        await transport.connect()
        try:
            # Verify `status` read works cleanly and never contains the token
            ota_st, state_st = await ble_ota.read_status(transport)
            status_json = json.dumps(ble_ota.format_status_dict(ota_st, state_st))
            assert token_hex not in status_json
            assert ota_st.slot == 0 and ota_st.confirmed == 1

            logs: list[str] = []
            after = await ble_ota.ble_deploy(
                transport,
                image,
                token_hex,
                reboot_timeout=5.0,
                sync_timeout=5.0,
                progress=logs.append,
            )
            assert after.confirmed == 1
            assert after.slot == 1
            assert after.refusal == 0
            assert backend.committed_image == img_bytes
            assert any("board is running" in line and image.build[:16] in line for line in logs), logs
            assert (await ble_ota.read_build(transport))["elf"] == image.build
            # Ensure token is never leaked in progress output
            assert all(token_hex not in line for line in logs)
            # Verify multiple 4 KB SYNC_WINDOW commands were sent
            sync_cmds = [
                proto.decode_ota_ctrl_cmd(data)
                for _, cid, data, _ in backend.write_log
                if cid == proto.CHAR_OTA_CTRL and data and data[0] == proto.OTA_OP_SYNC_WINDOW
            ]
            assert len(sync_cmds) == 3
            assert [c["window_offset"] for c in sync_cmds] == [0, 4096, 8192]
        finally:
            await transport.close()
    finally:
        await bridge.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case, error",
    [
        ("rolled back", "rolled back"),
        ("rolled back, old firmware", "rolled back"),
        ("wrong image", "not the image just sent"),
        ("another client's reply", "could not be read"),
        ("old firmware", None),
    ],
)
async def test_ble_ota_deploy_only_succeeds_when_the_new_image_is_running(case, error, monkeypatch):
    """After a rollback the OLD slot is confirmed and idle, exactly like a success,
    and firmware from before version reporting cannot say which image it is."""
    image = ble_ota.parse_image(make_valid_app_image(extra_len=5000))
    backend = bridge_mod.MockBleBackend(raw_ota_token=bytes.fromhex("11" * 32), reboot_delay_s=0.05)
    backend.boot_committed_image = not case.startswith("rolled back")
    if "old firmware" in case:
        backend.build = None
    if case == "wrong image":
        image = dataclasses.replace(image, build="ff" * 32)
    if case == "another client's reply":
        monkeypatch.setattr(backend, "_build_log_json", lambda _n: b'{"heart_rate":0}')
    bridge = bridge_mod.BleWifiBridge(backend=backend, bind="127.0.0.1", port=0)
    await bridge.start()
    try:
        transport = ble_ota.BridgeOtaTransport(f"ws://127.0.0.1:{bridge.bound_port}/treddy-ble-bridge")
        await transport.connect()
        try:
            logs: list[str] = []
            deploy = ble_ota.ble_deploy(transport, image, "11" * 32, reboot_timeout=2.0, progress=logs.append)
            if error:
                with pytest.raises(ble_ota.DeployError, match=error):
                    await deploy
            else:
                await deploy
                assert any("was not checked" in line for line in logs), logs
        finally:
            await transport.close()
    finally:
        await bridge.stop()


@pytest.mark.asyncio
async def test_ble_ota_deploy_hmac_rejection_and_no_token_leak():
    board_token = bytes.fromhex("11" * 32)
    wrong_token_hex = "99" * 32
    image = ble_ota.parse_image(make_valid_app_image(extra_len=5000))

    backend = bridge_mod.MockBleBackend(raw_ota_token=board_token)
    bridge = bridge_mod.BleWifiBridge(backend=backend, bind="127.0.0.1", port=0)
    await bridge.start()
    try:
        transport = ble_ota.BridgeOtaTransport(f"ws://127.0.0.1:{bridge.bound_port}/treddy-ble-bridge")
        await transport.connect()
        try:
            with pytest.raises(ble_ota.BleAttStatusError) as exc_info:
                await ble_ota.ble_deploy(transport, image, wrong_token_hex, progress=lambda _: None)
            assert exc_info.value.status == proto.ATT_AUTH_REQUIRED
            assert wrong_token_hex not in str(exc_info.value)
            assert backend.committed_image is None
        finally:
            await transport.close()
    finally:
        await bridge.stop()


@pytest.mark.parametrize(
    "state_kwargs,expected_substr",
    [
        ({"emu_spd": 25}, "emu_spd"),
        ({"bus_spd": 10}, "bus_spd"),
        ({"flags": proto.FLAG_RUNNING}, "program is running"),
        ({"flags": proto.FLAG_RELAY}, "relay is engaged"),
    ],
)
@pytest.mark.asyncio
async def test_ble_ota_deploy_refuses_active_belt_program_or_relay(state_kwargs, expected_substr):
    token_hex = "ab" * 32
    image = ble_ota.parse_image(make_valid_app_image(extra_len=1000))
    backend = bridge_mod.MockBleBackend(
        raw_ota_token=bytes.fromhex(token_hex),
        state=proto.StateFrame(**state_kwargs),
    )
    bridge = bridge_mod.BleWifiBridge(backend=backend, bind="127.0.0.1", port=0)
    await bridge.start()
    try:
        transport = ble_ota.BridgeOtaTransport(f"ws://127.0.0.1:{bridge.bound_port}/treddy-ble-bridge")
        await transport.connect()
        try:
            with pytest.raises(ble_ota.DeployError, match=expected_substr):
                await ble_ota.ble_deploy(transport, image, token_hex, progress=lambda _: None)
            # Must refuse BEFORE sending OTA BEGIN!
            ota_writes = [w for w in backend.write_log if w[1] == proto.CHAR_OTA_CTRL]
            assert ota_writes == []
        finally:
            await transport.close()
    finally:
        await bridge.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "marker, field, expected_substr",
    [
        (ble_ota.TEST_IMAGE_MARK, "test_image", "QEMU test image"),
        (ble_ota.DEVKIT_MARK, "devkit_image", "DevKit bring-up image"),
    ],
)
async def test_ble_ota_deploy_refuses_images_not_built_for_the_treadmill(marker, field, expected_substr):
    """Refused before the board is touched: any use of this transport fails the test."""

    class UntouchableTransport:
        def __getattr__(self, name):
            pytest.fail(f"transport.{name} used for an image that must be refused")

    image = ble_ota.parse_image(make_valid_app_image(extra=marker + b"\0" * 5000))
    assert getattr(image, field)
    with pytest.raises(ble_ota.DeployError, match=expected_substr):
        await ble_ota.ble_deploy(UntouchableTransport(), image, "ab" * 32, progress=lambda _: None)


@pytest.mark.asyncio
async def test_bleak_backend_forwards_each_notify_once_after_a_board_side_drop(monkeypatch):
    """A board-side drop leaves bleak's client with is_connected False but its
    private D-Bus connection open, and BlueZ keeps that connection's notify
    subscription until disconnect() releases it. After a quick reconnect BlueZ
    fed both the stale and the new subscription, so every notify reached the
    WebSocket twice. The fake below keeps a subscription live until
    disconnect(), as BlueZ does, and drives the real reconnect loop."""
    import types

    live: list = []  # (client, handler) pairs BlueZ would still feed
    clients: list = []

    class FakeClient:
        def __init__(self, target, disconnected_callback):
            self._on_drop = disconnected_callback
            self.is_connected = False
            clients.append(self)

        async def connect(self):
            self.is_connected = True

        async def start_notify(self, uuid, handler):
            live.append((self, handler))

        async def disconnect(self):
            self.is_connected = False
            live[:] = [(c, h) for c, h in live if c is not self]

        def board_drops_link(self):
            self.is_connected = False
            self._on_drop(self)

    class FakeScanner:
        @staticmethod
        async def find_device_by_address(address, timeout):
            return address

    monkeypatch.setitem(
        sys.modules, "bleak", types.SimpleNamespace(BleakClient=FakeClient, BleakScanner=FakeScanner)
    )

    got: list = []
    backend = bridge_mod.BleakBleBackend(
        address="D8:BF:C0:69:17:32", reconnect_base=0.01, reconnect_max=0.01
    )
    backend.set_notify_callback(lambda cid, data: got.append((cid, data)))

    async def until(cond):
        for _ in range(500):
            if cond():
                return
            await asyncio.sleep(0.01)
        raise AssertionError("timed out")

    await backend.start()
    try:
        await until(lambda: backend.is_connected)
        clients[0].board_drops_link()
        await until(lambda: len(clients) == 2 and backend.is_connected)

        abort_ack = bytes.fromhex("840000000000")
        for _client, handler in list(live):
            handler(None, bytearray(abort_ack))
        ota_notifies = [d for cid, d in got if cid == proto.CHAR_OTA_CTRL]
        assert ota_notifies == [abort_ack]
    finally:
        await backend.stop()
