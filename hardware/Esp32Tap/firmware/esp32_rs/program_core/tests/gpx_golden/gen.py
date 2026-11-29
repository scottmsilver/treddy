#!/usr/bin/env python3
"""Regenerate the GPX goldens from the Pi's own code.

    PYTHONPATH=<dir with gpxpy> python3 gen.py

Runs `python/server.py::_parse_gpx_to_intervals` UNMODIFIED (its source is
extracted with `ast`, so importing the FastAPI app is not needed) over every
fixture below and writes `<case>.gpx` plus `<case>.golden`:

    line 1:  program name
    then:    interval name TAB duration TAB speed TAB incline   (one per interval)

The Rust test `program_core::gpx::tests::golden_*` compares against these. The
GPX bytes are committed, so the Rust test does not need Python or gpxpy.
"""
import ast
import math
import pathlib
import sys

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE
while not (ROOT / "python" / "server.py").exists():
    ROOT = ROOT.parent


def extract(path, funcs, consts=()):
    """Exec just the named functions/constants of a module (no heavy imports)."""
    tree = ast.parse((ROOT / "python" / path).read_text())
    keep = [
        n
        for n in tree.body
        if (isinstance(n, ast.FunctionDef) and n.name in funcs)
        or (isinstance(n, ast.Assign) and getattr(n.targets[0], "id", None) in consts)
    ]
    ns = {}
    exec(compile(ast.Module(keep, []), path, "exec"), ns)
    return ns


engine = extract("program_engine.py", {"validate_interval"}, {"MIN_SPEED", "MAX_SPEED", "MAX_INCLINE", "MIN_DURATION"})
ns = {"validate_interval": engine["validate_interval"]}
ns.update({k: v for k, v in engine.items() if k.isupper()})
ns2 = extract("server.py", {"_parse_gpx_to_intervals"})
ns["_parse_gpx_to_intervals"] = ns2["_parse_gpx_to_intervals"]
ns2["_parse_gpx_to_intervals"].__globals__.update(ns)
parse = ns2["_parse_gpx_to_intervals"]


def gpx(points, extra_head="", extra_tail="", trkpt_tail=""):
    pts = "\n".join(
        f'<trkpt lat="{la}" lon="{lo}">' + (f"<ele>{el}</ele>" if el is not None else "") + trkpt_tail + "</trkpt>"
        for la, lo, el in points
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<gpx version="1.1" creator="t" xmlns="http://www.topografix.com/GPX/1/1">\n'
        + extra_head
        + f"<trk><name>t</name><trkseg>{pts}</trkseg></trk>\n"
        + extra_tail
        + "</gpx>\n"
    ).encode()


def walk(lat, lon, n, step_m, ele_fn, bearing_deg=90.0):
    out = []
    for i in range(n):
        out.append((round(lat, 7), round(lon, 7), round(ele_fn(i), 2)))
        d = step_m / 6371000.0
        b = math.radians(bearing_deg)
        la1, lo1 = math.radians(lat), math.radians(lon)
        la2 = math.asin(math.sin(la1) * math.cos(d) + math.cos(la1) * math.sin(d) * math.cos(b))
        lo2 = lo1 + math.atan2(math.sin(b) * math.sin(d) * math.cos(la1), math.cos(d) - math.sin(la1) * math.sin(la2))
        lat, lon = math.degrees(la2), (math.degrees(lo2) + 540) % 360 - 180
    return out


cases = {}
# The Pi's own unit-test route.
cases["basic"] = gpx([(47.6062, -122.3321, 0), (47.6062, -122.3260, 50), (47.6062, -122.3200, 100), (47.6062, -122.3140, 50)])
# Rolling hills: every label, a clamp (>15%), and negative grades.
hills = [0, 2, 5, 9, 14, 20, 26, 33, 41, 55, 70, 82, 80, 78, 70, 60, 50, 40, 35, 30, 30, 31, 31.5, 32, 60, 120]
cases["hills"] = gpx(walk(46.8523, -121.7603, len(hills), 60, lambda i: hills[i], 37.0))
# Sub-metre jitter (skipped segments) and a trailing partial segment.
jit = walk(40.0, -105.0, 40, 0.4, lambda i: 1600 + (i % 3), 10.0) + walk(40.0, -104.99, 6, 40, lambda i: 1600 + 3 * i, 45.0)
cases["jitter_trailing"] = gpx(jit)
# Points without elevation are skipped, in the middle and at the ends.
mixed = walk(35.0, -110.0, 20, 70, lambda i: 100 + 4 * i, 200.0)
mixed = [(la, lo, None if i in (0, 5, 6, 19) else el) for i, (la, lo, el) in enumerate(mixed)]
cases["missing_ele"] = gpx(mixed)
# Date line and a high latitude (haversine range reduction).
cases["dateline"] = gpx(walk(-16.5, 179.95, 12, 3000, lambda i: 10 * i, 90.0))
cases["high_lat"] = gpx(walk(69.5, 18.9, 12, 400, lambda i: 5 * (i % 4), 300.0))

# Garmin-style extras: extensions, comments, CDATA, wpt/rte (ignored), two
# trks and two trksegs, single-quoted attributes, a long root tag.
extra_head = (
    "<!-- a comment -->\n<metadata><name><![CDATA[ride <1> & more]]></name></metadata>\n"
    '<wpt lat="10" lon="10"><ele>9999</ele></wpt>\n<rte><rtept lat="1" lon="1"><ele>5</ele></rtept></rte>\n'
)
pts1 = walk(47.0, 8.0, 8, 90, lambda i: 400 + 6 * i, 80.0)
pts2 = walk(47.0, 8.02, 8, 90, lambda i: 450 - 3 * i, 85.0)


def tp(p, ext):
    la, lo, el = p
    return f"<trkpt lat='{la}' lon='{lo}'><ele>{el}</ele><time>2024-01-01T00:00:00Z</time>{ext}</trkpt>"


ext = "<extensions><gpxtpx:TrackPointExtension xmlns:gpxtpx='x'><gpxtpx:hr>140</gpxtpx:hr></gpxtpx:TrackPointExtension></extensions>"
body = (
    '<?xml version="1.0"?>\n<gpx xmlns="http://www.topografix.com/GPX/1/1" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
    'xsi:schemaLocation="http://www.topografix.com/GPX/1/1 http://www.topografix.com/GPX/1/1/gpx.xsd '
    + "http://www.garmin.com/xmlschemas/GpxExtensions/v3 http://www.garmin.com/xmlschemas/GpxExtensionsv3.xsd " * 3
    + '" creator="Garmin">\n'
    + extra_head
    + "<trk><trkseg>" + "".join(tp(p, ext) for p in pts1) + "</trkseg>"
    + "<trkseg>" + "".join(tp(p, "") for p in pts2) + "</trkseg></trk>\n"
    + "<trk><trkseg>" + tp((47.01, 8.05, 520), "") + tp((47.011, 8.052, 521.5), "") + "</trkseg></trk>\n</gpx>\n"
)
cases["garmin_mix"] = body.encode()
# Around the program cap.
cases["near_cap"] = gpx(walk(45.0, 7.0, 25, 105, lambda i: 300 + 70 * math.sin(i), 10.0))
# Scientific notation and padded numbers.
cases["number_forms"] = gpx(
    [("4.76062E1", "-1.223321e2", " 12.5 "), ("47.6065", "-122.3300", "+14"), ("47.607", "-122.329", "1.6e1"), ("47.6075", "-122.328", "20.")]
)

for name, data in sorted(cases.items()):
    (HERE / f"{name}.gpx").write_bytes(data)
    prog = parse(data)
    lines = [prog["name"]]
    for iv in prog["intervals"]:
        lines.append(f"{iv['name']}\t{iv['duration']}\t{iv['speed']}\t{iv['incline']}")
    (HERE / f"{name}.golden").write_text("\n".join(lines) + "\n")
    print(name, len(prog["intervals"]), prog["name"])
