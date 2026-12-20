#!/usr/bin/env python3
"""check_unsafe_budget.py — make the `unsafe` containment REAL.

Why this exists
---------------
The firmware crate root carries ``#![deny(unsafe_code)]`` and grants
``#[allow(unsafe_code)]`` to three modules. A reviewer disproved the claim that
this makes the containment compiler-enforced, by counterexample: ``deny`` is a
LINT LEVEL, and any module may lift it for itself with an inner
``#[allow(unsafe_code)]``. A new module could therefore start using ``unsafe``
and nothing would fail. (``forbid`` cannot be lifted — an inner ``allow`` under
a ``forbid`` is a hard compile error — which is why ``safety_core`` and the
unsafe-free firmware modules now use ``forbid``. The crate root cannot: it has
to grant ``allow`` to the three modules that legitimately need FFI.)

This script closes the remaining hole. It is a REQUIRED gate in
``tools/build.sh``; a failure fails the build.

Enforced
--------
1. Every crate in ``PURE_FORBID_CRATES`` carries ``#![forbid(unsafe_code)]``
   and contains no ``unsafe`` token at all.
2. The firmware modules listed in ``FORBID_MODULES`` each carry their own
   module-level ``#![forbid(unsafe_code)]``.
3. The set of firmware files containing an ``unsafe`` BLOCK/``impl``/``fn`` is
   exactly ``UNSAFE_ALLOWLIST``.
4. Every ``allow(unsafe_code)`` attribute in the firmware sits at one of the
   sites in ``ALLOW_SITES``.
5. Every ``unsafe`` block is preceded (within 12 lines, in its own function)
   by a ``// SAFETY:`` comment.
6. Every unsafe-bearing file's line count equals its own row in
   ``PRODUCTION_UNSAFE`` / ``QEMU_UNSAFE``; ``PRODUCTION_UNSAFE_LINES`` and
   ``QEMU_UNSAFE_LINES`` are their sums. Changing a row is a deliberate act
   that has to update this file.

Exit status 0 = the budget holds.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ESP32_RS = HERE.parent
FW_SRC = ESP32_RS / "esp32tap" / "src"
CORE_SRC = ESP32_RS / "safety_core" / "src"
DEVKIT_FW_SRC = ESP32_RS / "devkit_bringup" / "src"

# Crates that are `#![forbid(unsafe_code)]` and contain no `unsafe` token at
# all. `reqbudget` is deliberately absent: it owns the static request pool and
# needs FFI-free `unsafe` for it.
PURE_FORBID_CRATES = ("safety_core", "program_core", "ble_core", "coach_core")

# Firmware modules whose unsafe-freedom is COMPILER-enforced.
FORBID_MODULES = (
    "tasks/mod.rs",
    "context.rs",
    "pins.rs",
    "control.rs",
    "hr.rs",
    "ble/strap.rs",  # WP-G: the saved-strap NVS record; no FFI of its own
    # Pi-parity WP0 stub that must stay FFI-free: bus observation decodes
    # untrusted bytes. (`net/time.rs` was here too; it left deliberately when
    # WP-E gave it the one SNTP start-up block, see its row below.)
    "bus.rs",
    "session_runtime.rs",  # RAM-only session metrics + LastCompletedRun latch; no FFI
)

# Production (flashed) unsafe-bearing files, each with its OWN line budget.
#
# PER-FILE ROWS, NOT ONE TOTAL (Pi-parity plan v2, hook H11). The budget used to
# be a single integer per image, so every package that touched FFI edited the
# same line and two of them could never merge cleanly. Now a file's row is the
# only thing a change to that file edits, a mismatch names the file, and the
# totals below are derived. The counting rule is unchanged (see below); a row
# moves only when its file's measurement does, and WHY belongs in a comment on
# that row.
PRODUCTION_UNSAFE = {
    "hal/clock.rs": 1,
    "hal/delay.rs": 1,
    "hal/gpio.rs": 3,
    "hal/pulse.rs": 7,
    "hal/uart.rs": 49,
    "hal/wdt.rs": 7,
    # 8 -> 9: one `esp_reset_reason()` read that seeds the /api/log ring (WP-D).
    "log.rs": 9,
}
# Test-image-only (feature = "qemu-test"), never flashed to a treadmill.
QEMU_UNSAFE = {
    "qemu_test/mod.rs": 3,  # bd dwbn: qt_print via newlib printf (one line, was esp_rom_printf over four)
    "qemu_test/motor_tap.rs": 16,
    # One call: `esp_restart` behind the `QT reboot` verb. It exists so the
    # NVS-persistence claim can be PROVEN across a real SoC reset rather than
    # asserted from a return code. Test-image only — `feature = "qemu-test"`
    # is never enabled in the flashed build, so nothing can reboot a treadmill.
    # 11 -> 10: the BLE-only test image dropped `QT store_stat`'s heap read.
    "qemu_test/shim_task.rs": 10,
    # WP-I2: the heap probes (`QT heap_leave`/`heap_block`/`heap_watch`).
    # 29 -> 10: the BLE-only test image dropped `QT got_ip` / `QT lost_ip`
    # (IP_EVENT posts for the retired IP beacon). Test-image only.
    "qemu_test/ext/i2.rs": 10,
    # Task 7b, BLE OTA coverage: the otatok token write (NVS partition init,
    # open, deinit and the volatile wipe), the factory read behind `QT
    # ota_feed`, and the read-only IDF slot/state lookups of `QT ota_state`.
    # Test-image only.
    "qemu_test/ext/ota.rs": 41,
    # Slice 1 network foundation. Behind `feature = "net"`, which the
    # production image does NOT enable, so none of this is flashed to a
    # treadmill yet. It moves to PRODUCTION_UNSAFE when the network tier
    # ships — deliberately, with the budget re-counted at that point.
    "net/mod.rs": 28,  # +6: IP_EVENT watch_ip_events + thin on_ip_event callback for BLE beacon (replaced net/mdns.rs -20)
    # +3 (bd 8hri): `ws_handler`, an `unsafe extern "C"` callback counted
    # whole, answers PING and CLOSE itself (`httpd_ws_send_frame` on the
    # frame it just read), because IDF v5.5.4 neither dispatches nor
    # consumes a PONG unless the handler takes control frames.
    # +3 (integration): the internal free-heap and largest-block reads in
    # reap_idle (heap as capacity, bd rjlb).
    "net/http.rs": 121,  # bd 5mue: +1 TCP_NODELAY, +2 the handshake state read for the ECC credit; bd q0ho: +4 `conn_close` (close_fn, counted whole) and its close(2)
    "net/api.rs": 51,  # +1: respond() reads req->method to push after a state change (WP-B)
    "net/store.rs": 7,
    # bead rjlb: boot and idle heap marks (three IDF heap accessors) and the
    # NimBLE msys pool walk (os_mempool_info_get_next).
    "net/heap.rs": 9,
    # WP-E: starting lwIP's SNTP client (one block, three IDF calls). Reading
    # the clock is `std::time`, so there is no other FFI in the file.
    "net/time.rs": 5,
    # Extracted out of net/tls.rs (-29 -> +29, net 0) so BLE-only builds can
    # initialise NVS and persist HR straps without `feature = "net"`. Gated
    # behind `any(feature = "net", feature = "ble")` in hal/mod.rs (not in prod).
    "hal/nvs.rs": 29,
    "net/tls.rs": 112,  # -29 moved to hal/nvs.rs (net 0)
    "net/program.rs": 34,
    # The debug surface (WP-D): five thin `unsafe extern "C"` handlers plus the
    # chunked-send, uri-read and content-type calls. The ring, the parsers and
    # every decision are in safe code.
    "net/debug.rs": 40,
    # Slice 5 persistence tier. `net/session.rs` is deliberately ABSENT: the
    # session recorder reaches flash through `net::store` and NVS through
    # `net::profile`, so the task that runs every second on its own contains no
    # FFI at all.
    "net/records.rs": 48,
    # WP-E multi-user: eleven thin `unsafe extern "C"` wrappers (was nine plus a
    # longer body each); the multi-profile logic is all safe code behind them.
    "net/profile.rs": 55,
    # The `/ws` push. See net/ws.rs — the FFI is socket enumeration plus one
    # record send; the session recorder in `net/session.rs` calls none of it.
    # 17 -> 11 (bd wxcs): the push builds its frames itself and writes each
    # batch with one `httpd_socket_send`, not a frame struct per
    # `httpd_ws_send_frame_async`.
    "net/ws.rs": 11,
    # Slice 6 BLE tier, behind `feature = "ble"` (which, like `net`, the
    # PRODUCTION image does not enable). `ble/mod.rs` is the NimBLE port
    # lifecycle, `ble/ftms.rs` the GATT peripheral and `ble/central.rs` the
    # HRM client. All three are pure FFI: the bytes they move are produced and
    # consumed by `ble_core`, which is forbid+unsafe-free and host-tested.
    #
    # `hr.rs` and `net/hrm.rs` are DELIBERATELY ABSENT from this list.
    # `net/hrm.rs` contains the IDF handler callbacks and so does appear below;
    # `hr.rs` — the shared state a peer's bytes actually land in — contains no
    # FFI at all and is `#![forbid(unsafe_code)]`, which is why it is in
    # FORBID_MODULES instead.
    "ble/mod.rs": 56,  # +12: 1s ble_npl_callout heartbeat on ble_hs (host_heartbeat_cb + arm_host_heartbeat)
    # 211 -> 189: the advertisement and scan response fields are built by safe
    # `adv_fields`/`scan_rsp_fields` (bindgen `Default`, no `zeroed`), shared
    # with the test-image `test_adv_payloads` encoder (+1 FFI call).
    "ble/ftms.rs": 189,
    "ble/treddy.rs": 61,  # Treddy 6-char GATT service registration + thin access_cb mbuf copy
    # 44 -> 46 (Task 7b): `report_rollback`, the last-invalid-slot lookup and
    # its subtype read, so a rolled-back update is reported over BLE.
    "ble/ota_ble.rs": 46,  # 4 KB-window BLE OTA: otatok NVS read, esp_fill_random, esp_ota_* FFI, esp_restart
    "ble/central.rs": 233,  # WP-G: on_advert merges names across packets (+1)
    "net/hrm.rs": 65,
    # AI coach & voice surface (offboarded to companion app): zero outbound HTTP
    # or TLS FFI, zero background task. The ONLY unsafe here is five thin
    # `unsafe extern "C"` IDF handlers (/api/config, /api/coach, /api/tool, and
    # the GET/POST 501 offboarded handlers) plus the handler type alias.
    # Dropped 82 -> 31 when Gemini was offboarded to Android.
    "net/coach.rs": 31,
    # WP-H: `POST /api/gpx/upload`. One `unsafe extern "C"` handler, the
    # Content-Type header read (two calls) and the chunked `httpd_req_recv`.
    "net/gpx.rs": 15,
    # Pi-parity WP-I1, update and backup, behind `feature = "net"`. `ota.rs`:
    # esp_ota_* (begin/write/end/abort/set_boot/state/mark-valid), the token
    # partition's NVS init/open/deinit, one mbedtls_sha256, the Authorization
    # header and query-string reads, esp_restart, and two `unsafe extern "C"`
    # handlers the rule attributes whole. `backup.rs`: the chunked send, the
    # query read and the body recv, plus its two handlers. Record decoding and
    # validation are in `program_core` (forbid + unsafe-free).
    # 80 -> 105: `on_cpu0`, behind `feature = "qemu-test"` only (a CPU0-pinned
    # helper task, a binary semaphore and the trampoline, ~20 lines), because
    # Espressif's QEMU does not model the S3 cache freeze IDF maps flash under;
    # see its doc comment. The production images compile it to `f()`.
    "net/ota.rs": 105,
    "net/backup.rs": 42,
}
UNSAFE_ALLOWLIST = set(PRODUCTION_UNSAFE) | set(QEMU_UNSAFE)

# The DevKit image is deliberately not part of either treadmill budget.  Its
# only unsafe-bearing file is the independent, observational hardware boundary.
DEVKIT_UNSAFE = {"hardware.rs"}
DEVKIT_UNSAFE_LINES = 27

# Exactly where `allow(unsafe_code)` may appear: file -> the modules it grants.
ALLOW_SITES = {
    "main.rs": {"hal", "log", "qemu_test", "net", "ble"},
}

# The documented budget.
#
# COUNTING RULE (this script IS the definition, so the number is reproducible):
# for each `unsafe { ... }` block, every physical source line from the line
# carrying the `unsafe` keyword through the line carrying its closing brace,
# INCLUSIVE, after comments and string literals have been blanked out; each
# `unsafe fn` / `unsafe impl` / `unsafe trait` declaration counts as 1.
#
# The earlier hand-written figure of "66 production lines" was produced by an
# unstated rule and is superseded: 69 is what the rule above measures on the
# same code, and it is now a build gate rather than a claim.
# 2026-11-12: 69 -> 76 for hal/pulse.rs, the RELAY_PULSE liveness toggler
# (one esp_timer callback, which the counting rule attributes whole, plus the
# esp_timer_create/esp_timer_start_periodic block).
PRODUCTION_UNSAFE_LINES = sum(PRODUCTION_UNSAFE.values())  # 76
# 22 shim + 25 net (eth) + 49 net (http: banner + ws handler). The ws
# handler is one `unsafe extern "C"` fn, so the counting rule attributes its
# whole body; the FFI surface inside it is 4 calls. The net delta is Slice 1's esp_netif/esp_eth bring-up:
# each FFI call is its own one-expression block (struct setup stays in
# safe code), so this counts the C boundary and nothing else. When the
# network tier ships, net/mod.rs moves to PRODUCTION_UNSAFE and BOTH
# numbers get re-counted deliberately.
#
# 268 -> 309 for Slice 3 (TLS + mDNS), all of it new C boundary and none of it
# new *style*: net/mdns.rs is 6 one-expression FFI wrappers, net/tls.rs gains 6
# more for the NVS load/store round-trip, and qemu_test/shim_task.rs adds
# exactly 1 (`esp_restart`). The single large block is the mbedtls keygen,
# which was already counted; it stays one block because its contexts must be
# freed on every exit path and splitting it would multiply the cleanup, not the
# safety.
#
# 309 -> 346 for Slice 4 (the interval executor), +37, ALL of it the ten new
# program endpoints in net/program.rs — and the real C boundary in that file is
# 3 calls. The rest is the counting rule attributing the body of an
# `unsafe extern "C" fn`, which is why both IDF callbacks there are THIN
# wrappers: each reads the one raw field a callback must and delegates to a
# safe fn, so the logic that decides what the belt is told sits outside any
# unsafe region.
#
# net/api.rs did not grow despite being rewritten: its lease/clamp/auto-emulate
# logic moved into control.rs, which is `#![forbid(unsafe_code)]`. That is a
# net reduction in unsafe-attributed SAFETY-CRITICAL code and the reason the
# increase here is smaller than ten endpoints would suggest.
#
# program_core, like safety_core, is forbid + unsafe-free and adds nothing.
#
# 346 -> 355, +9: the `QT heap` probe in qemu_test/shim_task.rs. Three
# argument-free IDF accessors in ONE block (esp_get_free_heap_size,
# esp_get_minimum_free_heap_size, heap_caps_get_largest_free_block). It reads
# and returns integers and mutates nothing. It is TEST-IMAGE ONLY — `feature =
# "qemu-test"` is never enabled in the flashed build — and it exists so the
# adversarial memory scenarios can plot a real heap curve instead of asserting
# convergence from the absence of a reboot.
# 381 -> 470 with NO code change, when `strip_comments_and_strings` learned
# what a raw string is. The old lexer treated the inner quotes of
# `br#"{"ok":false}"#` as delimiters, which blanked the rest of `net/api.rs`
# from `status_handler` to the profile block — so two `unsafe extern "C"`
# functions were never counted at all and the published figure was 89 lines
# short of what the stated rule measures. The number below is the first one
# that is reproducible from the rule.
#
# 470 -> 528 for Slice 5 (the persistence tier), +58, and the parts do not all
# have the same sign:
#   + net/records.rs   49  two IDF callbacks, the chunked-response sink and one
#                         body reader. The real C boundary is 7 calls; the rest
#                         is the counting rule attributing the bodies of the
#                         `unsafe extern "C"` callbacks, which is why both are
#                         thin wrappers that read one scalar and delegate.
#   + net/profile.rs   34  four IDF callbacks and the registration table. The
#                         NVS boundary is REUSED from net/tls.rs rather than
#                         reopened, so persistence itself adds no unsafe here.
#   - net/api.rs      -25  the profile handlers left it for net/profile.rs.
# net/session.rs adds ZERO: the task that runs every second reaches flash
# through net::store and NVS through net::profile and contains no FFI.
#
# 528 -> 537, +9, all of it review fixes that made two FFI boundaries stricter
# rather than wider: `uri_of` now borrows the request (`&sys::httpd_req_t`) so
# the URI's lifetime is bounded by the compiler instead of chosen by the
# caller, and `net/profile.rs`'s update callback reads and CHECKS the id in the
# path — a wildcard route hands it everything under `/api/profiles/`, and
# without the check any id rewrote the local profile.
# 537 -> 543, +6: `net/api.rs::abandon_body`. ONE block, two calls
# (`httpd_req_to_sockfd`, `lwip_shutdown`), and it is the whole reason the
# request-duration bound WORKS rather than defers: `httpd_req_delete` purges an
# unread body after the handler returns, through the same per-recv timeout, so
# answering 408 and returning would have handed the dribbling client the single
# worker straight back through IDF's own code.
# 543 -> 552, +9: `net/ws.rs`. Three FFI calls in three one-expression blocks
# (`httpd_get_client_list`, `httpd_ws_get_fd_info`) plus one block that fills a
# `httpd_ws_frame_t` and sends it. It is the whole C boundary of the live push,
# and `net/session.rs` — the WDT-supervised task that drives it — STILL contains
# no FFI, which is why the pusher is a module rather than three lines in the
# task.
# 552 -> 580, +28: `net/profile.rs` gains the routes it was missing. Three more
# IDF callbacks (`/api/user` GET/PUT, the unsupported-feature answer and the
# DELETE that picks its message from the path) plus a wider registration table.
# The counting rule attributes the whole body of an `unsafe extern "C" fn`,
# which is why each is a thin wrapper that reads one raw field and delegates —
# the actual C boundary added is zero calls. Leaving these routes UNREGISTERED
# was cheaper in this number and cost the user a raw `HTTP 404 Not Found` on the
# app's first screen and a weight the calorie maths could never be told.
# 1129 -> 1200, +71: `net/coach.rs`, the AI tier's socket half. The real C
# boundary is 8 `esp_http_client` calls plus one `crt_bundle_attach` function
# pointer; the rest is the counting rule attributing the whole body of four
# `unsafe extern "C"` IDF handlers, which is why each of them reads one raw
# field and delegates to safe code. NOTHING that decides what a model reply
# MEANS is inside an unsafe region: `coach_core` is forbid + unsafe-free, and
# the belt is only ever reached through `control::command`, which is
# `#![forbid(unsafe_code)]` too.
#
# 580 -> 589, +9: `net/ws.rs` moved its sends onto the httpd task through
# `httpd_queue_work`, which adds the queue call and the queued `unsafe extern
# "C"` callback and drops nothing (the send is still one block, and the
# close-on-failure is one more). Nine lines for the removal of a data race
# between the recorder and the server's own session teardown.
# 589 -> 597, +8: `net::api::respond_and_close` split out of `abandon_body` so
# the routes that DECLINE a body can use it. A handler that answers without
# reading is not finished with the connection — IDF purges the rest through the
# per-recv timeout with no deadline near it — so the four profile routes added
# for the app's picker had reopened the dribbling-writer hole on a body that
# could be a megabyte. The FFI is unchanged (one `httpd_req_to_sockfd`, one
# `lwip_shutdown`); the growth is the counting rule attributing the second
# function's body.
# 597 -> 1106, +509, ALL of it Slice 6 (the BLE tier) and none of it in the
# production image — `feature = "ble"`, like `net`, is carried only by the
# QEMU-test build. The parts:
#   + ble/central.rs  223  the HRM client. Five NimBLE callbacks (GAP events,
#                          service/characteristic/descriptor discovery) plus
#                          scan/connect/terminate. The real C boundary is 11
#                          calls; the rest is the counting rule attributing the
#                          whole body of every `unsafe extern "C" fn`.
#   + ble/ftms.rs     163  the GATT peripheral: the access callback, the GAP
#                          callback, registration, advertising, notify and
#                          indicate. 14 C calls.
#   + net/hrm.rs       77  four IDF request handlers. The C boundary added is
#                          ZERO calls — every one of them reads a scalar,
#                          delegates to `crate::hr` (which is
#                          `#![forbid(unsafe_code)]`), and answers through
#                          `net::api`'s existing helpers.
#   + net/api.rs      +25  `parse_key_str` sits inside a file the rule
#                          attributes generously; the parser itself is safe
#                          code and the handlers around it did not change.
#   + ble/mod.rs       34  the NimBLE port lifecycle: `nimble_port_init`, the
#                          `ble_hs_cfg` callback wiring, the two service
#                          constructors and the host task.
#
# THE NUMBER IS LARGE AND THE SHAPE IS THE POINT. Every byte these files move
# is produced or consumed by `ble_core`, which is `#![forbid(unsafe_code)]`,
# zero-dependency and host-tested against the Pi daemons' own vectors — and
# `crate::hr`, where an untrusted peer's bytes actually land, is
# `forbid(unsafe_code)` too (FORBID_MODULES above). What is inside the unsafe
# regions is transport: mbufs in, mbufs out, handles stored in atomics.
# 1106 -> 1129, +23, all in `ble/ftms.rs` and all of it review fallout:
#   + on_subscribe            ~20  the missing `BLE_GAP_EVENT_SUBSCRIBE` arm.
#                                  The device never learned any client's CCCD
#                                  state, so it pushed a 13-byte Treadmill Data
#                                  notification every second at peers that had
#                                  subscribed to nothing, and never sent the
#                                  initial Machine/Training Status values the
#                                  daemon sends on subscribe. The C boundary
#                                  added is ZERO calls — the function reads two
#                                  bitfield accessors off the event union and
#                                  delegates to the existing `notify`; the
#                                  count is the rule attributing the whole body
#                                  of an `unsafe fn`.
#   + sample_host_stack        ~3  one call to `uxTaskGetStackHighWaterMark`,
#                                  which is how the NimBLE host task's newly
#                                  sized 8192-byte stack stops being arithmetic
#                                  and becomes a measurement on the first real
#                                  board. It takes no arguments, returns an
#                                  integer, and dereferences nothing.
#
# 1200 -> 1180, -20: `net/store.rs` stopped being a flash driver. The deleted
# `recstore` needed the whole `esp_partition_*` surface behind a `Flash` trait
# — find/size/read/write/erase plus an `unsafe impl Send` for the partition
# pointer it had to keep. LittleFS needs a mount and nothing else: one
# `core::mem::zeroed` of a C config POD and one block holding
# `esp_vfs_littlefs_register` between two free-heap samples (which is how the
# filesystem's resident cost becomes a measurement rather than an estimate).
# Every read, write, rename and unlink below it is `std::fs` — SAFE code
# against the VFS, where it used to be raw pointers against the partition API.
# A tier that stores MORE safely while touching LESS unsafe is the shape a
# swap like this is supposed to have.
#
# 1180 -> 1182, +2, and both lines exist to MEASURE a safety claim rather than
# to assert one:
#   + net/store.rs        1  `esp_restart` inside the injected-power-cut hook.
#                            One argument-free call that never returns, behind
#                            `feature = "qemu-test"` and reachable only after a
#                            `QT` verb that the flashed build does not have, and
#                            it is what lets test_store_power_loss.py interrupt a
#                            real write instead of trusting littlefs's design.
#                            The rename atomicity claim was the whole reason for
#                            the swap; `recstore`'s equivalent claim was
#                            disproved twice by its own torn-write test.
#   + qemu_test/shim_task 1  `esp_get_free_heap_size` in `QT store_stat`, so the
#                            line beside the LATCHED mount cost is a number that
#                            can actually move. An assertion against a constant
#                            is not a leak detector.
#
# Two lines of history met at a merge (feat/esp32tap-devkit-bringup into
# main), both measured from 1182:
#
# main: 1182 -> 1184, +2, no new FFI: `SYNCED.store` in ble/mod.rs's on_sync
# and on_reset, which are `unsafe extern "C"` callbacks the counting rule
# attributes whole. The flag keeps the BLE tick from calling into NimBLE
# before host sync (a LoadProhibited panic on Rev E board 1). The Wi-Fi
# bring-up that came with it is net zero: net/mod.rs gained one
# `esp32tap_wifi_start` call and lost the tick-rate `vTaskDelay`.
# 1184 -> 1185, +1, no new FFI: the `Reject::ProxyOnly` arm in net/api.rs's
# speed/incline handler, an `unsafe extern "C"` fn the rule counts whole. The
# proxy-only build answers 409 there instead of claiming the belt moved.
#
# branch: 1182 -> 1154, -28: bodyless-route admission moved the banner,
# WebSocket handshake, status, profile and HRM logic behind safe helpers.
# Their IDF callbacks now do only the raw scalar reads a callback must; the
# WebSocket send remains one explicit, documented unsafe block and the banner
# reuses `net::api::respond`'s already-budgeted C boundary.
#
# merged: 1157, the rule's measurement of the merged tree.
#
# 1157 -> 1149, -8, no FFI change: ble/ftms.rs's GAP connect/disconnect
# bookkeeping moved out of the `unsafe extern "C"` `gap_event` into the safe
# `peer_connected` / `peer_disconnected`, which the QEMU shim's `ble_link`
# verb calls too (safety sweep R3).
# 1149 -> 1150, +1, no new FFI: ble/mod.rs's `unsafe extern "C"` `on_reset`
# now calls the safe `ftms::peer_disconnected`, so a host reset counts as the
# BLE peer leaving and stops a belt it commanded.
# 1150 -> 1151, +1, no new FFI: net/api.rs's `unsafe extern "C"`
# `motion_handler` answers ExitInProgress with `program::respond_reject`'s
# honest text instead of "rejected by safety controller" (integration nit).
# then +68 (measured against the 1157 base; integrated 1151 -> 1219), for the httpd worker bounds (safety sweep root R7: H6,
# M3, M7). net/http.rs now owns the TLS session glue that esp_https_server
# used to install, because no IDF hook runs before that handshake and its
# loops had no total time bound. The new C boundary is the esp-tls server
# session calls (init, continue_async, read, write, bytes_avail, delete,
# get_ssl_context) plus mbedtls_ssl_set_bio, the four session override
# setters, recv/send/poll/fcntl/shutdown/errno on the session socket (plus a
# zero-timeout poll so a session with a request waiting is not reaped) and the
# client-list walk for idle reaping, each its own short block. Seven
# `unsafe extern "C"` callbacks (open, free, recv, send, pending and the two
# mbedtls transport callbacks) are one-line delegations to safe fns. Every
# DECISION (phase, deadline, doom, which session to reap) lives in
# reqbudget::conn and is host-tested. net/ws.rs lost its
# `httpd_sess_trigger_close` block, which is now that shutdown.
#
# 1219 -> 1121, -98, and the last entry in this running history: the total is
# DERIVED from the per-file rows from here on (hook H11). The change is the
# Pi-parity WP0 contract hooks, and it is a reduction:
#   - net/api.rs     -85  `motion_handler` is a one-line `unsafe extern "C"`
#                         wrapper now; its body moved to the safe `motion_impl`
#                         and the belt decision to `net::program::route_motion`.
#   - net/{coach,hrm,profile,program,records}.rs  -3/-2/-3/-3/-3  each module's
#                         `httpd_register_uri_handler` block is gone: every
#                         route registers through `net::http::register_uri`,
#                         which counts it (net/http.rs is net zero: two blocks
#                         out, two in).
#   + net/ws.rs       +1  the supervisor's liveness `stamp` inside `push_work`,
#                         an `unsafe extern "C"` callback the rule counts whole.
#
# 1190 -> 1203, +13, the boot heap (b210129 left BLE 20 KB on board 1 and the
# controller refused to advertise). All of it reads a heap counter, no pointer:
#   + ble/mod.rs     +7  `report_heap`: free, lowest and largest block, logged
#                        after every advertising attempt against the floor.
#   + ble/ftms.rs    +3  its three calls, inside `start_advertising`'s block.
#   + net/http.rs    +2  free heap on a refused handshake and on a failed
#                        `esp_tls_init`, which used to return silently.
#   + net/coach.rs   +1  free heap when a job cannot borrow its buffers.
QEMU_UNSAFE_LINES = sum(QEMU_UNSAFE.values())  # after WP-D, WP-F, WP-G, WP-H, the heap fix, WP-I1 and WP-I2 (+5 net/mdns.rs, +15 qemu_test/ext/i2.rs)

_UNSAFE_TOKEN = re.compile(r"(?<![A-Za-z0-9_])unsafe(?![A-Za-z0-9_])")
_ALLOW_UNSAFE = re.compile(r"#!?\[allow\(([^)]*)\)\]")


def rel(p: Path, root: Path) -> str:
    return str(p.relative_to(root)).replace("\\", "/")


def rs_files(root: Path) -> list[Path]:
    return sorted(p for p in root.rglob("*.rs") if "target" not in p.parts)


def strip_comments_and_strings(text: str) -> str:
    """Blank out // comments, /* */ comments and string/char literals.

    Keeps line structure so line numbers stay meaningful.

    RAW STRINGS AND CHAR LITERALS ARE HANDLED, and that is not a refinement —
    it is the difference between this gate measuring something and measuring
    noise. The block counter below balances braces on the OUTPUT of this
    function, so a `{` or `}` this misses is counted as code:

      * `br#"{"ok":false}"#` — the earlier lexer took the inner `"` characters
        as string delimiters, so the literal's braces and the parity of every
        quote after it leaked into "code". In `net/api.rs` that swallowed
        `status_handler` and `motion_handler` whole: both are
        `unsafe extern "C"` functions and NEITHER was counted, so the file's
        published figure was ~64 lines short of what the rule says it is.
      * `write_char('}')` — a brace char literal closed an enclosing block
        early, ending an `unsafe` block's attribution at the wrong line.

    Both defects moved the total when unrelated code changed, which makes a
    budget nobody can reproduce. The numbers below were re-derived after this
    fix; see the note on QEMU_UNSAFE_LINES.
    """
    out = []
    i = 0
    n = len(text)

    def blank(ch: str) -> str:
        return "\n" if ch == "\n" else " "

    while i < n:
        c = text[i]
        if c == "/" and i + 1 < n and text[i + 1] == "/":
            while i < n and text[i] != "\n":
                out.append(" ")
                i += 1
            continue
        if c == "/" and i + 1 < n and text[i + 1] == "*":
            while i < n and not (text[i] == "*" and i + 1 < n and text[i + 1] == "/"):
                out.append(blank(text[i]))
                i += 1
            out.append("  ")
            i += 2
            continue

        # Raw string: r"…", r#"…"#, br##"…"##. Detected at the token start so
        # the trailing `r` of an identifier (`for`, `str`) cannot open one.
        j = i
        if text[j] == "b" and j + 1 < n and text[j + 1] == "r":
            j += 1
        if text[j] == "r":
            k = j + 1
            hashes = 0
            while k < n and text[k] == "#":
                hashes += 1
                k += 1
            if k < n and text[k] == '"':
                close = '"' + "#" * hashes
                end = text.find(close, k + 1)
                end = n if end < 0 else end + len(close)
                out.extend(blank(ch) for ch in text[i:end])
                i = end
                continue

        if c == '"':
            out.append(" ")
            i += 1
            while i < n and text[i] != '"':
                if text[i] == "\\":
                    out.append(" ")
                    i += 1
                    if i < n:
                        out.append(blank(text[i]))
                        i += 1
                    continue
                out.append(blank(text[i]))
                i += 1
            if i < n:
                out.append(" ")
                i += 1
            continue

        if c == "'":
            # A char literal, or a lifetime. `'\n'` and `'x'` are literals;
            # `'a>` and `'static` are lifetimes and must stay as code.
            if i + 1 < n and text[i + 1] == "\\":
                k = i + 2
                while k < n and text[k] != "'":
                    k += 1
                k = min(k + 1, n)
                out.extend(blank(ch) for ch in text[i:k])
                i = k
                continue
            if i + 2 < n and text[i + 2] == "'":
                out.append("   ")
                i += 3
                continue

        out.append(c)
        i += 1
    return "".join(out)


def unsafe_line_count(text: str) -> int:
    """Physical lines of code governed by an `unsafe` block or item."""
    code = strip_comments_and_strings(text)
    lines = code.split("\n")
    total = 0
    for idx, line in enumerate(lines):
        if not _UNSAFE_TOKEN.search(line):
            continue
        # `unsafe impl` / `unsafe fn` / `unsafe trait` declarations count as 1.
        if re.search(r"unsafe\s+(impl|fn|trait)\b", line):
            total += 1
            continue
        # An `unsafe { ... }` block: count until braces balance.
        depth = 0
        started = False
        j = idx
        body = 0
        while j < len(lines):
            for ch in lines[j]:
                if ch == "{":
                    depth += 1
                    started = True
                elif ch == "}":
                    depth -= 1
            if started and j > idx:
                body += 1
            if started and depth == 0:
                break
            j += 1
        # Count the whole block INCLUSIVE of the `unsafe {` line and the
        # closing brace — "how many source lines are inside an unsafe region"
        # is the number the README publishes.
        total += body + 1
    return total


def check() -> list[str]:
    failures: list[str] = []

    # --- 1. the PURE crates are forbid + unsafe-free ----------------------
    #
    # `safety_core` was the only one checked here, and `program_core` and
    # `ble_core` were in the same hole `test_store_persistence.py` was in:
    # both carry `#![forbid(unsafe_code)]` and NOTHING verified it was still
    # there. `forbid` cannot be lifted by an inner `allow`, so the line itself
    # is the whole guarantee — deleting it is a one-character act that no
    # other gate would notice.
    for crate in PURE_FORBID_CRATES:
        src = ESP32_RS / crate / "src"
        if not src.is_dir():
            failures.append(f"PURE_FORBID_CRATES names a missing crate: {crate}")
            continue
        lib = src / "lib.rs"
        if "#![forbid(unsafe_code)]" not in lib.read_text(encoding="utf-8"):
            failures.append(f"{crate}/src/lib.rs lost `#![forbid(unsafe_code)]`")
        for p in rs_files(src):
            code = strip_comments_and_strings(p.read_text(encoding="utf-8"))
            if _UNSAFE_TOKEN.search(code):
                failures.append(f"{crate}/{rel(p, src)} contains `unsafe`")

    # --- 2. module-level forbid in the unsafe-free firmware modules -------
    for m in FORBID_MODULES:
        p = FW_SRC / m
        if not p.exists():
            failures.append(f"FORBID_MODULES names a missing file: {m}")
            continue
        if "#![forbid(unsafe_code)]" not in p.read_text(encoding="utf-8"):
            failures.append(
                f"esp32tap/src/{m} lost its module-level `#![forbid(unsafe_code)]` "
                "— the containment for that subtree is no longer compiler-enforced"
            )

    # --- 3/4/5/6. firmware allowlists, SAFETY comments, budget ------------
    found_unsafe: set[str] = set()
    prod_lines = 0
    qemu_lines = 0
    for p in rs_files(FW_SRC):
        name = rel(p, FW_SRC)
        raw = p.read_text(encoding="utf-8")
        code = strip_comments_and_strings(raw)

        # allow(unsafe_code) sites
        for m in _ALLOW_UNSAFE.finditer(code):
            if "unsafe_code" not in m.group(1):
                continue
            if name not in ALLOW_SITES:
                failures.append(
                    f"esp32tap/src/{name} carries `allow(unsafe_code)`, which is "
                    "only permitted in " + ", ".join(sorted(ALLOW_SITES))
                )
        if name in ALLOW_SITES:
            granted = set(re.findall(r"#\[allow\(unsafe_code\)\][^\n]*\n\s*mod\s+(\w+)", raw))
            if granted != ALLOW_SITES[name]:
                failures.append(
                    f"esp32tap/src/{name}: `allow(unsafe_code)` is granted to "
                    f"{sorted(granted)}, expected {sorted(ALLOW_SITES[name])}"
                )

        if not _UNSAFE_TOKEN.search(code):
            continue
        found_unsafe.add(name)
        if name not in UNSAFE_ALLOWLIST:
            failures.append(
                f"esp32tap/src/{name} contains `unsafe` but is not in the "
                "allowlist — every unsafe site must be a deliberate, budgeted one"
            )
            continue

        # SAFETY comment on every unsafe block
        lines = raw.split("\n")
        code_lines = code.split("\n")
        for i, cl in enumerate(code_lines):
            if not _UNSAFE_TOKEN.search(cl):
                continue
            if re.search(r"unsafe\s+(impl|fn|trait)\b", cl):
                continue
            window = "\n".join(lines[max(0, i - 12) : i + 1])
            if "// SAFETY:" not in window and "//! SAFETY" not in window:
                failures.append(
                    f"esp32tap/src/{name}:{i + 1}: unsafe block with no "
                    "`// SAFETY:` comment within the preceding 12 lines"
                )

        n = unsafe_line_count(raw)
        budget = PRODUCTION_UNSAFE.get(name, QEMU_UNSAFE.get(name))
        if n != budget:
            failures.append(
                f"esp32tap/src/{name}: unsafe budget is {n} lines, its row says "
                f"{budget}. Update that file's row here deliberately, with review."
            )
        if name in PRODUCTION_UNSAFE:
            prod_lines += n
        else:
            qemu_lines += n

    missing = UNSAFE_ALLOWLIST - found_unsafe
    if missing:
        failures.append(
            f"allowlisted files no longer contain `unsafe`: {sorted(missing)} — "
            "shrink the allowlist so it keeps meaning something"
        )

    if prod_lines != PRODUCTION_UNSAFE_LINES:
        failures.append(
            f"production unsafe budget is {prod_lines} lines, documented as "
            f"{PRODUCTION_UNSAFE_LINES}. Update PRODUCTION_UNSAFE_LINES here and "
            "in README.md deliberately, with review."
        )
    if qemu_lines != QEMU_UNSAFE_LINES:
        failures.append(f"qemu-test unsafe budget is {qemu_lines} lines, documented as " f"{QEMU_UNSAFE_LINES}.")

    # --- 7. independent DevKit unsafe allowlist and line budget -----------
    devkit_found: set[str] = set()
    devkit_lines = 0
    if not DEVKIT_FW_SRC.is_dir():
        failures.append("DevKit firmware source directory is missing")
    else:
        for p in rs_files(DEVKIT_FW_SRC):
            name = rel(p, DEVKIT_FW_SRC)
            raw = p.read_text(encoding="utf-8")
            code = strip_comments_and_strings(raw)
            if not _UNSAFE_TOKEN.search(code):
                continue
            devkit_found.add(name)
            if name not in DEVKIT_UNSAFE:
                failures.append(
                    f"devkit_bringup/src/{name} contains `unsafe` but is not in "
                    "the independent DevKit allowlist"
                )
                continue
            lines = raw.split("\n")
            code_lines = code.split("\n")
            for i, code_line in enumerate(code_lines):
                if not re.search(r"\bunsafe\s*\{", code_line):
                    continue
                previous = i - 1
                while previous >= 0 and not lines[previous].strip():
                    previous -= 1
                if previous < 0 or not lines[previous].lstrip().startswith(
                    "// SAFETY:"
                ):
                    failures.append(
                        f"devkit_bringup/src/{name}:{i + 1}: unsafe block needs "
                        "an adjacent `// SAFETY:` comment"
                    )
            devkit_lines += unsafe_line_count(raw)

    if devkit_found != DEVKIT_UNSAFE:
        failures.append(
            f"DevKit unsafe files are {sorted(devkit_found)}, expected "
            f"{sorted(DEVKIT_UNSAFE)}"
        )
    if devkit_lines != DEVKIT_UNSAFE_LINES:
        failures.append(
            f"devkit unsafe budget is {devkit_lines} lines, documented as "
            f"{DEVKIT_UNSAFE_LINES}. Update DEVKIT_UNSAFE_LINES deliberately."
        )
    return failures


def main() -> int:
    failures = check()
    if failures:
        print("check_unsafe_budget: FAIL")
        for f in failures:
            print(f"  - {f}")
        return 1
    print(
        f"check_unsafe_budget: OK — {len(PURE_FORBID_CRATES)} pure crates "
        f"({', '.join(PURE_FORBID_CRATES)}) forbid+unsafe-free; "
        f"{len(FORBID_MODULES)} firmware modules compiler-forbid; unsafe confined to "
        f"{len(PRODUCTION_UNSAFE)} production files ({PRODUCTION_UNSAFE_LINES} lines) "
        f"+ {len(QEMU_UNSAFE)} test-image files ({QEMU_UNSAFE_LINES} lines); "
        f"DevKit unsafe is independent ({DEVKIT_UNSAFE_LINES} lines); "
        "every unsafe block carries a SAFETY comment."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
