"""Fills the try-out server with a household, a treadmill and 59 invented runs, the way a tablet and
a phone would. Run by `scripts/server-dev.sh --with-runs`."""

import json
import random
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import UTC, datetime, timedelta

SITE, OWNER = sys.argv[1:]
MINE, SAMS = 47, 12
PROGRAMS = ["Easy walk", "Hill climb", "5 x 2 min intervals", None]
random.seed(1)
cookies = {}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_):
        return None


browser = urllib.request.build_opener(NoRedirect)


def visit(url, form=None):
    """One page, as a browser without an http client library: our cookies want https."""
    request = urllib.request.Request(urllib.parse.urljoin(SITE, url), headers={"Origin": SITE})
    request.add_header("Cookie", "; ".join(f"{k}={v}" for k, v in cookies.items()))
    if form is not None:
        request.data = urllib.parse.urlencode(form).encode()
    try:
        answer = browser.open(request)
    except urllib.error.HTTPError as redirect:
        answer = redirect
        if answer.code != 303:
            raise
    for cookie in answer.headers.get_all("Set-Cookie", []):
        name, value = cookie.split(";")[0].split("=", 1)
        cookies[name] = value
    return answer.headers.get("Location"), answer.read().decode()


def submit(url, **form):
    _, page = visit(url)
    form["csrf"] = re.search(r'name="csrf" value="([^"]+)"', page)[1]
    return visit(url, form)


def tablet(method, path, body, key=None):
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    request = urllib.request.Request(SITE + path, json.dumps(body).encode(), headers, method=method)
    with urllib.request.urlopen(request) as answer:
        return json.load(answer)


def invented_run(short):
    seconds = random.randint(5, 55) if short else random.randint(8, 55) * 60
    miles = seconds / 3600 * random.uniform(2.0, 4.5)
    ended = datetime.now(UTC) - timedelta(days=random.triangular(0, 84, 10), hours=1)
    program = None if short else random.choice(PROGRAMS)
    return {
        "id": str(uuid.uuid4()),
        "started_at": (ended - timedelta(seconds=seconds)).isoformat(),
        "ended_at": ended.isoformat(),
        "utc_offset_min": -480,
        "elapsed": seconds,
        "distance": round(miles, 3),
        "vert_feet": round(miles * random.uniform(0, 300), 1),
        "calories": round(miles * 105),
        "end_reason": "program_complete" if program else "user_stop",
        "program_name": program,
        "program_completed": program is not None,
        "is_manual": program is None,
    }


broker, _ = visit("/auth/start")
callback, _ = visit(broker.replace("/identity/start?", "/finish?") + "&as=" + OWNER)
visit(callback)
submit("/welcome", name="Alex")
people = [{"local_id": "a", "name": "Alex"}, {"local_id": "s", "name": "Sam"}]
pairing = tablet("POST", "/v1/pairings", {"kind": "treadmill", "name": "Kitchen treadmill", "people": people})
submit(pairing["url"], household="Home", person0="me", person1="new")
for local_id, count in [("a", MINE), ("s", SAMS)]:
    runs = [invented_run(short=i % 7 < 5) for i in range(count)]  # most real ones are short too
    answer = tablet("POST", "/v1/runs", {"local_id": local_id, "runs": runs}, pairing["key"])
    assert len(answer["saved"]) == count, answer
print(f"Added {MINE + SAMS} invented runs. Sign in as {OWNER} to see them.")
