"""Pi-parity WP-E: records, persistence and profile limits.

What each test here pins, and the Pi behaviour it matches:

  * A workout save at capacity is REFUSED with `{"ok":false,"error":...}`;
    the device used to evict the oldest saved workout silently (gap #21).
  * The run set holds 50, not 4 (gap #22), and the whole store's lists stay
    inside a stated cost with it full.
  * A profile name may be 50 characters and a rename re-derives the initials
    from `name[0]` (gap #23).
  * Resume derives its interval from the ELAPSED time and treats
    `elapsed >= total` as completed (gap #15, resume side), and the history
    write-back and coach `load_workout` hooks do what the Pi's do.
  * Dates exist only once the clock has been synced (gap #37).

Every wait is on a guest-observed fact, never `time.sleep(n)` standing in for
guest time (see test_records.py).
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "qemu_harness"))
from conftest import *  # noqa: F401,F403,E402
from test_records import armed, booted, http, poll, program  # noqa: E402

WORKOUT_CAP = 20
RUN_CAP = 50
# The mount's price tag, `QT store_stat resident=`: index arrays + what
# esp_vfs_littlefs_register took. Was 992 bytes with 4 run slots and no
# profiles; the index is the only term that moves (5 bytes a slot now: a
# sequence and an owner), so 130 slots is about 650 + 792 mount.
RESIDENT_BOUND = 2000


def two_interval(name):
    return {
        "name": name,
        "intervals": [
            {"name": "A", "duration": 60, "speed": 2.0, "incline": 0.0},
            {"name": "B", "duration": 60, "speed": 3.0, "incline": 0.0},
        ],
    }


def stat(s):
    line = s.cmd_ok("QT store_stat")
    return {k: int(v) for k, v in (kv.split("=") for kv in line.split() if "=" in kv)}


# ---------------------------------------------------------------------------
# #21: refuse, never evict
# ---------------------------------------------------------------------------


def test_a_save_at_capacity_is_refused_and_evicts_nothing(qemu):
    s = booted(qemu)
    ids = []
    for i in range(WORKOUT_CAP):
        st, body = http(s, "POST", "/api/workouts", {"program": program(f"K{i:02d}"), "source": "manual"})
        assert st == 200 and body["ok"] is True, (i, body)
        ids.append(body["workout"]["id"])

    st, body = http(s, "POST", "/api/workouts", {"program": program("One Too Many"), "source": "manual"})
    assert st == 200, (st, body)
    assert body["ok"] is False and isinstance(body["error"], str) and len(body["error"]) > 10, body

    st, listed = http(s, "GET", "/api/workouts")
    names = {w["program"]["name"] for w in listed}
    assert len(listed) == WORKOUT_CAP, len(listed)
    # THE OLDEST SURVIVES. It is what the old behaviour destroyed.
    assert "K00" in names and "One Too Many" not in names, sorted(names)

    # Making room makes the save work again.
    st, body = http(s, "DELETE", f"/api/workouts/{ids[0]}")
    assert st == 200 and body["ok"] is True, body
    st, body = http(s, "POST", "/api/workouts", {"program": program("Now It Fits"), "source": "manual"})
    assert st == 200 and body["ok"] is True, body
    st, listed = http(s, "GET", "/api/workouts")
    assert len(listed) == WORKOUT_CAP and any(w["program"]["name"] == "Now It Fits" for w in listed)

    # The refusal is not a side effect of a stale index: it survives a reboot.
    before = s.line_count()
    s.cmd("QT reboot")
    s.wait_log(r"https server up on :8000", timeout=180, since_line=before)
    st, body = http(s, "POST", "/api/workouts", {"program": program("After Reboot"), "source": "manual"})
    assert body["ok"] is False, body
    st, listed = http(s, "GET", "/api/workouts")
    assert len(listed) == WORKOUT_CAP, len(listed)


# ---------------------------------------------------------------------------
# #22: 50 runs, and what it costs
# ---------------------------------------------------------------------------


def test_fifty_runs_are_kept_newest_first_and_the_lists_stay_cheap(qemu, record_property):
    s = booted(qemu)
    base = stat(s)
    assert base["resident"] < RESIDENT_BOUND, base

    out = s.cmd_ok("QT run_fill 55")
    assert "wrote=55" in out, out
    assert stat(s)["runs"] == RUN_CAP, stat(s)

    st, runs = http(s, "GET", "/api/runs")
    assert st == 200 and len(runs) == RUN_CAP, len(runs)
    # Newest first, and the OLDEST FIVE are the ones evicted.
    assert runs[0]["elapsed"] == 60 + 54, runs[0]
    assert runs[-1]["elapsed"] == 60 + 5, runs[-1]

    # The history and workout lists join every row against the run set
    # (`last_run_for`). Fill both and time them: a request that scans 50 run
    # heads per list must still answer well inside the client's 10 s timeout
    # even on this slow emulated flash.
    for i in range(20):
        http(s, "POST", "/api/program/load", program(f"H{i:02d}", duration=60 + i))
    for i in range(10):
        http(s, "POST", "/api/workouts", {"program": program(f"W{i:02d}", duration=60 + i), "source": "manual"})
    for path in ("/api/programs/history", "/api/workouts", "/api/runs"):
        t0 = time.monotonic()
        st, body = http(s, "GET", path)
        dt = time.monotonic() - t0
        assert st == 200 and len(body) > 0, (path, st)
        print(f"MEASURED {path} rows={len(body)} seconds={dt:.2f}")
        record_property(f"seconds{path.replace('/', '_')}", f"{dt:.2f}")
        assert dt < 8.0, f"{path} took {dt:.1f}s with the run set full"

    after = stat(s)
    print(f"MEASURED store_stat before={base} after={after}")
    record_property("mount_resident_bytes", str(after["resident"]))
    assert after["resident"] < RESIDENT_BOUND, after


# ---------------------------------------------------------------------------
# #23: profile name and initials
# ---------------------------------------------------------------------------


def test_a_name_may_be_fifty_characters_and_a_rename_rederives_initials(qemu):
    s = booted(qemu)
    long_name = "q" * 50
    st, body = http(s, "PUT", "/api/profiles/local", {"name": long_name})
    assert st == 200 and body["ok"] is True, body
    assert body["profile"]["name"] == long_name, body["profile"]["name"]
    assert body["profile"]["initials"] == "Q", body

    st, body = http(s, "PUT", "/api/profiles/local", {"name": "zelda"})
    assert body["profile"]["initials"] == "Z", body

    # Initials the request GIVES win; a request with no name leaves them alone.
    st, body = http(s, "PUT", "/api/profiles/local", {"name": "bob", "initials": "XY"})
    assert body["profile"]["initials"] == "XY", body
    st, body = http(s, "PUT", "/api/profiles/local", {"weight_lbs": 170})
    assert body["profile"]["initials"] == "XY" and body["profile"]["name"] == "bob", body

    before = s.line_count()
    s.cmd("QT reboot")
    s.wait_log(r"https server up on :8000", timeout=180, since_line=before)
    st, profiles = http(s, "GET", "/api/profiles")
    assert profiles[0]["name"] == "bob" and profiles[0]["initials"] == "XY", profiles


# ---------------------------------------------------------------------------
# #15 resume side
# ---------------------------------------------------------------------------


def test_resume_takes_the_interval_from_elapsed(qemu):
    s = armed(qemu)
    st, _ = http(s, "POST", "/api/program/load", two_interval("Two Parts"))
    assert st == 200
    st, hist = http(s, "GET", "/api/programs/history")
    hid = hist[0]["id"]

    # What a stopped session can leave: 90 s elapsed, but a stale interval 0.
    out = s.cmd_ok(f"QT rec_progress {hid} 90 0")
    assert "ok=1" in out, out
    st, body = http(s, "POST", f"/api/programs/history/{hid}/resume")
    assert st == 200 and body["ok"] is True and body["running"] is True, body
    assert body["current_interval"] == 1, body
    assert body["total_elapsed"] >= 90, body
    http(s, "POST", "/api/program/stop")


def test_elapsed_at_or_past_the_total_counts_as_completed(qemu):
    s = armed(qemu)
    st, _ = http(s, "POST", "/api/program/load", two_interval("All Done"))
    st, hist = http(s, "GET", "/api/programs/history")
    hid = hist[0]["id"]
    assert hist[0]["completed"] is False

    # Stopped in its last second: the `completed` flag was never set, but there
    # is no time left to resume into.
    s.cmd_ok(f"QT rec_progress {hid} 120 1")
    st, body = http(s, "POST", f"/api/programs/history/{hid}/resume")
    assert st == 200 and body["ok"] is False, body
    assert "completed" in body["error"].lower(), body
    st, state = http(s, "GET", "/api/program")
    assert state["running"] is False, state
    s.stop_pacer()


# ---------------------------------------------------------------------------
# H9 hooks
# ---------------------------------------------------------------------------


def test_write_back_replaces_the_program_and_keeps_the_progress(qemu):
    s = booted(qemu)
    http(s, "POST", "/api/program/load", two_interval("Original"))
    st, hist = http(s, "GET", "/api/programs/history")
    hid = hist[0]["id"]
    s.cmd_ok(f"QT rec_progress {hid} 45 0")

    out = s.cmd_ok(f"QT rec_wb {hid} Mutated")
    assert "ok=1" in out, out
    st, hist = http(s, "GET", "/api/programs/history")
    assert len(hist) == 1, hist
    assert hist[0]["id"] == hid and hist[0]["program"]["name"] == "Mutated", hist[0]
    assert hist[0]["last_elapsed"] == 45.0, hist[0]

    n0 = s.line_count()
    s.cmd("QT rec_wb h9999 Nope")
    s.wait_log(r"QTERR rec_wb not_found", timeout=15, since_line=n0)


def test_load_saved_workout_loads_by_name_and_counts_the_use(qemu):
    s = booted(qemu)
    st, body = http(s, "POST", "/api/workouts", {"program": two_interval("Tempo 20"), "source": "manual"})
    assert body["ok"] is True, body

    out = s.cmd_ok("QT rec_load_saved tempo 20")  # the coach heard it lower-case
    assert "ok=1" in out, out
    st, prog = http(s, "GET", "/api/program")
    assert prog["program"]["name"] == "Tempo 20", prog
    st, listed = http(s, "GET", "/api/workouts")
    assert listed[0]["times_used"] == 1, listed[0]
    st, hist = http(s, "GET", "/api/programs/history")
    assert hist[0]["program"]["name"] == "Tempo 20", hist[0]

    out = s.cmd_ok("QT rec_load_saved No Such Workout")
    assert "ok=0" in out, out


def test_load_workout_takes_the_pi_id_then_a_history_id(qemu):
    """The coach's `load_workout` tool passes the Pi's `id` argument
    (`server.py` `_exec_fn`: the saved workout by id first, then the history
    entry by id). The integration found the hook matching by NAME only, so a
    tool call carrying the id the app and the Pi use loaded nothing."""
    s = booted(qemu)
    st, body = http(s, "POST", "/api/workouts", {"program": two_interval("By Id"), "source": "manual"})
    assert body["ok"] is True, body
    wid = body["workout"]["id"]
    out = s.cmd_ok(f"QT rec_load_saved {wid}")
    assert "ok=1" in out, out
    st, prog = http(s, "GET", "/api/program")
    assert prog["program"]["name"] == "By Id", prog
    st, listed = http(s, "GET", "/api/workouts")
    assert listed[0]["times_used"] == 1, listed[0]

    http(s, "POST", "/api/program/load", program("Only In History"))
    http(s, "POST", "/api/program/load", program("Later"))
    st, hist = http(s, "GET", "/api/programs/history")
    hid = {h["program"]["name"]: h["id"] for h in hist}["Only In History"]
    out = s.cmd_ok(f"QT rec_load_saved {hid}")
    assert "ok=1" in out, out
    st, prog = http(s, "GET", "/api/program")
    assert prog["program"]["name"] == "Only In History", prog


def test_export_visits_every_record(qemu):
    s = booted(qemu)
    for i in range(3):
        http(s, "POST", "/api/program/load", program(f"E{i}"))
    http(s, "POST", "/api/workouts", {"program": program("EW"), "source": "manual"})
    s.cmd_ok("QT run_fill 2")
    out = s.cmd_ok("QT export_count")
    assert "history=3" in out and "workouts=1" in out and "runs=2" in out, out


# ---------------------------------------------------------------------------
# #37: dates only once synced
# ---------------------------------------------------------------------------


def test_dates_exist_only_once_the_clock_is_synced(qemu):
    s = booted(qemu)
    http(s, "POST", "/api/program/load", program("Before Sync"))
    st, hist = http(s, "GET", "/api/programs/history")
    assert hist[0]["created_at"] == "", hist[0]

    s.cmd_ok("QT time_set 1700000000")
    http(s, "POST", "/api/program/load", program("After Sync"))
    st, hist = http(s, "GET", "/api/programs/history")
    by_name = {h["program"]["name"]: h for h in hist}
    assert by_name["After Sync"]["created_at"] == "2023-11-14T22:13:20Z", by_name["After Sync"]
    assert by_name["Before Sync"]["created_at"] == "", by_name["Before Sync"]

    st, body = http(s, "POST", "/api/workouts", {"history_id": by_name["After Sync"]["id"]})
    assert body["workout"]["created_at"] == "2023-11-14T22:13:20Z", body

    # And it is flash content: it survives a reboot.
    before = s.line_count()
    s.cmd("QT reboot")
    s.wait_log(r"https server up on :8000", timeout=180, since_line=before)
    st, listed = http(s, "GET", "/api/workouts")
    assert listed[0]["created_at"] == "2023-11-14T22:13:20Z", listed[0]
