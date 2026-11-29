"""Pi-parity WP-E multi-user: N profiles, a session-only guest, and the
`profile_changed` /ws frame (gap #24, critic A6).

What is proven here, and why it needs a guest rather than a host test:

  * Profiles are created, listed, selected, edited and deleted, and the choice
    survives a reboot.
  * EVERYTHING is per profile: history, saved workouts and runs are invisible to
    another profile, and an id from another profile is "not found" — the Pi's
    ownership check, which here is the store's filter.
  * Records written BEFORE profiles existed stay readable, as profile 0. (The
    byte-level guarantee is a host test in `program_core::record`; the end-to-end
    one is that profile 0 keeps the records of a device that never had profiles
    — the `local` profile here is exactly that.)
  * Guest is session-only: it does not survive a reboot, and `convert` turns its
    data into a real profile.
  * Switching is refused while a workout runs.
  * `profile_changed` reaches an open socket when the active profile changes.
"""

from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "qemu_harness"))
import wsc  # noqa: E402
from conftest import *  # noqa: F401,F403,E402
from test_records import armed, booted, http, program  # noqa: E402


def reboot(s):
    before = s.line_count()
    s.cmd("QT reboot")
    s.wait_log(r"https server up on :8000", timeout=180, since_line=before)


def save_workout(s, name):
    st, body = http(s, "POST", "/api/workouts", {"program": program(name), "source": "manual"})
    assert st == 200 and body["ok"] is True, body
    return body["workout"]["id"]


def workout_names(s):
    st, listed = http(s, "GET", "/api/workouts")
    assert st == 200, listed
    return sorted(w["program"]["name"] for w in listed)


def create(s, name, **extra):
    st, body = http(s, "POST", "/api/profiles", {"name": name, **extra})
    assert st == 200, (st, body)
    return body


def select(s, pid):
    st, body = http(s, "POST", "/api/profile/select", {"id": pid})
    assert st == 200 and body["ok"] is True, (st, body)
    return body


def test_profiles_are_created_listed_selected_and_survive_a_reboot(qemu):
    s = booted(qemu)
    p = create(s, "Alice", weight_lbs=130)
    assert p["id"] == "p1" and p["name"] == "Alice" and p["initials"] == "A", p
    assert p["color"].startswith("#") and p["weight_lbs"] == 130.0 and p["has_avatar"] is False, p

    st, profiles = http(s, "GET", "/api/profiles")
    assert [x["id"] for x in profiles] == ["local", "p1"], profiles

    sel = select(s, "p1")
    assert sel["profile"]["id"] == "p1" and sel["guest_mode"] is False, sel
    st, active = http(s, "GET", "/api/profile/active")
    assert active["profile"]["id"] == "p1" and active["guest_mode"] is False, active
    # `/api/user` follows the selection: the calorie maths uses THIS weight.
    st, user = http(s, "GET", "/api/user")
    assert user["weight_lbs"] == 130, user

    st, body = http(s, "POST", "/api/profile/select", {"id": "p9"})
    assert st == 404 and body["ok"] is False, (st, body)

    reboot(s)
    st, profiles = http(s, "GET", "/api/profiles")
    assert [x["id"] for x in profiles] == ["local", "p1"], profiles
    st, active = http(s, "GET", "/api/profile/active")
    assert active["profile"]["id"] == "p1", active


def test_at_most_four_profiles(qemu):
    s = booted(qemu)
    for n in ("B", "C", "D"):
        create(s, n)
    st, body = http(s, "POST", "/api/profiles", {"name": "E"})
    assert st == 409 and body["ok"] is False and len(body["error"]) > 10, (st, body)
    st, profiles = http(s, "GET", "/api/profiles")
    assert len(profiles) == 4, profiles
    st, body = http(s, "POST", "/api/profiles", {})
    assert st == 400, (st, body)


def test_everything_is_per_profile_and_ids_do_not_cross(qemu):
    s = booted(qemu)
    local_w = save_workout(s, "Local Workout")
    http(s, "POST", "/api/program/load", program("Local Program"))
    create(s, "Alice")

    select(s, "p1")
    assert workout_names(s) == [], "a new profile must start empty"
    st, hist = http(s, "GET", "/api/programs/history")
    assert hist == [], hist
    alice_w = save_workout(s, "Alice Workout")
    # The other profile's id is not at any position this profile can name.
    st, body = http(s, "POST", f"/api/workouts/{local_w}/load")
    assert body["ok"] is False, body
    st, body = http(s, "DELETE", f"/api/workouts/{local_w}")
    assert body["ok"] is False, body

    select(s, "local")
    assert workout_names(s) == ["Local Workout"], workout_names(s)
    st, hist = http(s, "GET", "/api/programs/history")
    assert [h["program"]["name"] for h in hist] == ["Local Program"], hist
    st, body = http(s, "DELETE", f"/api/workouts/{alice_w}")
    assert body["ok"] is False, body
    assert workout_names(s) == ["Local Workout"]

    # ...and it is flash content: it is the same after a reboot.
    reboot(s)
    assert workout_names(s) == ["Local Workout"]
    select(s, "p1")
    assert workout_names(s) == ["Alice Workout"]


def test_each_profile_has_its_own_capacity(qemu):
    s = booted(qemu)
    for i in range(20):
        save_workout(s, f"L{i:02d}")
    st, body = http(s, "POST", "/api/workouts", {"program": program("L20"), "source": "manual"})
    assert body["ok"] is False, body
    create(s, "Alice")
    select(s, "p1")
    # Another profile's full set does not take this one's room.
    save_workout(s, "A00")
    assert workout_names(s) == ["A00"]


def test_deleting_a_profile_removes_its_records_and_refuses_the_active_one(qemu):
    s = booted(qemu)
    create(s, "Alice")
    select(s, "p1")
    save_workout(s, "Alice Workout")

    st, body = http(s, "DELETE", "/api/profiles/p1")
    assert st == 200 and body["ok"] is False and len(body["error"]) > 10, body
    st, body = http(s, "DELETE", "/api/profiles/p7")
    assert st == 404, (st, body)

    select(s, "local")
    st, body = http(s, "DELETE", "/api/profiles/p1")
    assert st == 200 and body["ok"] is True, body
    st, profiles = http(s, "GET", "/api/profiles")
    assert [x["id"] for x in profiles] == ["local"], profiles
    n = int(s.cmd_ok("QT store_stat").split("workouts=")[1].split()[0])
    assert n == 0, f"{n} workouts left in flash after their profile was deleted"

    # A new profile reusing the slot does not inherit the old one's data.
    p = create(s, "Carol")
    assert p["id"] == "p1", p
    select(s, "p1")
    assert workout_names(s) == [], workout_names(s)

    # A deleted profile stays deleted across a reboot (its NVS key is a
    # tombstone, not a leftover).
    select(s, "local")
    st, body = http(s, "DELETE", "/api/profiles/p1")
    assert body["ok"] is True, body
    reboot(s)
    st, profiles = http(s, "GET", "/api/profiles")
    assert [x["id"] for x in profiles] == ["local"], profiles


def test_guest_is_session_only_and_never_survives_a_reboot(qemu):
    s = booted(qemu)
    save_workout(s, "Mine")
    st, body = http(s, "POST", "/api/profile/guest")
    assert st == 200 and body["ok"] is True and body["guest_mode"] is True, body
    st, active = http(s, "GET", "/api/profile/active")
    assert active["guest_mode"] is True and active["profile"] is None, active

    assert workout_names(s) == [], "a guest sees none of the profile's data"
    save_workout(s, "Guest Workout")
    assert workout_names(s) == ["Guest Workout"]
    # Guest settings are the guest's own, not the profile's.
    st, u = http(s, "PUT", "/api/user", {"weight_lbs": 111})
    assert u["weight_lbs"] == 111, u
    st, profiles = http(s, "GET", "/api/profiles")
    assert [x["id"] for x in profiles] == ["local"] and profiles[0]["weight_lbs"] == 154.0, profiles

    reboot(s)
    st, active = http(s, "GET", "/api/profile/active")
    assert active["guest_mode"] is False and active["profile"]["id"] == "local", active
    assert workout_names(s) == ["Mine"], "the guest's records are removed at mount"
    n = int(s.cmd_ok("QT store_stat").split("workouts=")[1].split()[0])
    assert n == 1, f"{n} workouts in flash; the guest's was not purged"


def test_guest_data_converts_into_a_real_profile(qemu):
    s = booted(qemu)
    save_workout(s, "Mine")
    http(s, "POST", "/api/profile/guest")
    save_workout(s, "Guest Workout")

    st, p = http(s, "POST", "/api/profile/guest/convert", {"name": "Bob", "initials": "BB", "weight_lbs": 190})
    assert st == 200 and p["id"] == "p1" and p["name"] == "Bob" and p["initials"] == "BB", p
    st, active = http(s, "GET", "/api/profile/active")
    assert active["guest_mode"] is False and active["profile"]["id"] == "p1", active
    assert workout_names(s) == ["Guest Workout"], workout_names(s)
    select(s, "local")
    assert workout_names(s) == ["Mine"], workout_names(s)

    reboot(s)
    select(s, "p1")
    assert workout_names(s) == ["Guest Workout"], "converted data must be durable"

    # Not in guest mode: nothing to convert.
    st, body = http(s, "POST", "/api/profile/guest/convert", {"name": "Eve"})
    assert st == 409 and body["ok"] is False, (st, body)


def test_switching_is_refused_while_a_workout_runs(qemu):
    s = armed(qemu)
    create(s, "Alice")
    st, body = http(s, "POST", "/api/program/start", program("Long Run", speed=3.0, duration=3600))
    assert st == 200 and body["running"] is True, body

    st, body = http(s, "POST", "/api/profile/select", {"id": "p1"})
    assert st == 409 and body["ok"] is False, (st, body)
    st, body = http(s, "POST", "/api/profile/guest")
    assert st == 409 and body["ok"] is False, (st, body)
    st, active = http(s, "GET", "/api/profile/active")
    assert active["profile"]["id"] == "local" and active["guest_mode"] is False, active

    http(s, "POST", "/api/program/stop")
    s.stop_pacer()


def test_the_active_profile_change_reaches_an_open_socket(qemu):
    s = booted(qemu)
    create(s, "Alice")
    with wsc.WsClient(s) as ws:
        hello = ws.frame(timeout=20)
        assert hello["type"] == "connection", hello

        select(s, "p1")
        frames = ws.collect(4)
        changed = [f for f in frames if f["type"] == "profile_changed"]
        assert changed, [f["type"] for f in frames]
        assert changed[-1]["profile"]["id"] == "p1" and changed[-1]["guest_mode"] is False, changed[-1]

        http(s, "POST", "/api/profile/guest")
        frames = ws.collect(4)
        changed = [f for f in frames if f["type"] == "profile_changed"]
        assert changed and changed[-1]["profile"] is None and changed[-1]["guest_mode"] is True, changed

        # Editing the profile in effect announces too; editing another does not.
        select(s, "p1")
        ws.collect(2)
        http(s, "PUT", "/api/profiles/p1", {"name": "Alicia"})
        frames = ws.collect(4)
        changed = [f for f in frames if f["type"] == "profile_changed"]
        assert changed and changed[-1]["profile"]["name"] == "Alicia", changed
        http(s, "PUT", "/api/profiles/local", {"name": "Someone Else"})
        frames = ws.collect(3)
        assert not [f for f in frames if f["type"] == "profile_changed"], frames


def test_a_longer_path_does_not_edit_or_delete_the_profile_its_prefix_names(qemu):
    s = booted(qemu)
    create(s, "Alice")
    st, body = http(s, "PUT", "/api/profiles/p1/whatever", {"name": "Hijack"})
    assert st == 404, (st, body)
    st, body = http(s, "DELETE", "/api/profiles/p1/whatever")
    assert st == 404, (st, body)
    st, profiles = http(s, "GET", "/api/profiles")
    assert [p["name"] for p in profiles] == ["Runner", "Alice"], profiles
    # A select whose id is missing or malformed selects nothing.
    st, body = http(s, "POST", "/api/profile/select", {"nope": "p1"})
    assert st == 404, (st, body)
