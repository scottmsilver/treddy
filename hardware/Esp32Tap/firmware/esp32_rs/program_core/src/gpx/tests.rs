//! GPX parser tests: goldens from the Pi's own `_parse_gpx_to_intervals`,
//! hostile-input bounds, and the multipart splitter.

use super::multipart::{boundary_from_content_type, MpError, Splitter};
use super::*;

fn render(p: &Program) -> String {
    let mut s = format!("{}\n", p.name.as_str());
    for iv in p.intervals() {
        // Same rendering as gen.py: python prints floats with str().
        let speed = format!("{}.{}", iv.speed.get() / 10, iv.speed.get() % 10);
        let incl = iv.incline.get();
        let incline = if incl % 2 == 0 { format!("{}", incl / 2) } else { format!("{}.5", incl / 2) };
        s.push_str(&format!("{}\t{}\t{}\t{}\n", iv.name.as_str(), iv.duration_s(), speed, incline));
    }
    s
}

fn stream(bytes: &[u8], chunk: usize) -> Result<Program, GpxError> {
    let mut p = GpxParser::new();
    for c in bytes.chunks(chunk) {
        p.feed(c)?;
    }
    p.finish()
}

macro_rules! golden {
    ($name:ident, $file:literal) => {
        #[test]
        fn $name() {
            let gpx: &[u8] = include_bytes!(concat!("../../tests/gpx_golden/", $file, ".gpx"));
            let want = include_str!(concat!("../../tests/gpx_golden/", $file, ".golden"));
            // Python's `str(float)` prints `3.1`, `0.5`; our incline of an
            // integer is `7` where Python prints `7` (validate gives a float
            // `7.0`; gen.py wrote it through f-string, so normalise both).
            let norm = |s: &str| s.replace(".0\n", "\n");
            let got = render(&parse_gpx(gpx).expect("parses"));
            assert_eq!(norm(&got), norm(want), "{}", $file);
            // Chunking must never change the answer.
            for chunk in [1usize, 3, 61, 4096] {
                assert_eq!(render(&stream(gpx, chunk).unwrap()), got, "{} chunk {}", $file, chunk);
            }
        }
    };
}

golden!(golden_basic, "basic");
golden!(golden_hills, "hills");
golden!(golden_jitter_trailing, "jitter_trailing");
golden!(golden_missing_ele, "missing_ele");
golden!(golden_dateline, "dateline");
golden!(golden_high_lat, "high_lat");
golden!(golden_garmin_mix, "garmin_mix");
golden!(golden_near_cap, "near_cap");
golden!(golden_number_forms, "number_forms");

fn route(n: usize, step_deg: f64) -> Vec<u8> {
    let mut s = String::from(
        "<?xml version=\"1.0\"?><gpx xmlns=\"http://www.topografix.com/GPX/1/1\"><trk><trkseg>",
    );
    for i in 0..n {
        s.push_str(&format!(
            "<trkpt lat=\"{:.7}\" lon=\"{:.7}\"><ele>{}</ele></trkpt>",
            40.0 + i as f64 * step_deg,
            -105.0,
            100 + (i % 17)
        ));
    }
    s.push_str("</trkseg></trk></gpx>");
    s.into_bytes()
}

#[test]
fn maths_matches_std() {
    fn reference(lat1: f64, lon1: f64, lat2: f64, lon2: f64) -> f64 {
        let (dlat, dlon) = ((lat2 - lat1).to_radians(), (lon2 - lon1).to_radians());
        let a = (dlat / 2.0).sin().powi(2)
            + lat1.to_radians().cos() * lat2.to_radians().cos() * (dlon / 2.0).sin().powi(2);
        2.0 * 6_371_000.0 * a.sqrt().asin()
    }
    let mut worst = 0.0f64;
    for la1 in [-89.9_f64, -45.0, 0.0, 12.3456, 47.6, 89.9] {
        for lo1 in [-179.9, -122.3, 0.0, 8.5, 179.9] {
            for (dla, dlo) in [(0.0, 0.0), (0.00001, 0.0), (0.001, 0.002), (0.5, -0.5), (3.0, 20.0), (-7.0, 179.0), (0.0, 359.0)] {
                let (la2, lo2) = ((la1 + dla).clamp(-90.0, 90.0), (lo1 + dlo + 540.0) % 360.0 - 180.0);
                let got = haversine_m(la1, lo1, la2, lo2);
                let want = reference(la1, lo1, la2, lo2);
                if want > 1.0 {
                    worst = worst.max((got - want).abs() / want);
                }
            }
        }
    }
    assert!(worst < 1e-9, "relative haversine error {worst}");
}

#[test]
fn number_parser_matches_std() {
    for s in [
        "0", "1", "-1", "+2.5", "47.6062095", "-122.3321", "1e3", "1E-3", "12.5e+2", "0.1", ".5", "5.", "123456789012345678901234", "0.000000000000000000001",
        "99999999999999999999.5", "1e22", "3.14159265358979323846",
    ] {
        let got = parse_f64(s.as_bytes()).unwrap_or_else(|| panic!("{s}"));
        let want: f64 = s.parse().unwrap();
        assert!(((got - want) / want.max(1e-300)).abs() < 1e-14, "{s}: {got} vs {want}");
    }
    // Exactly equal on the fast path (what a coordinate is).
    for s in ["47.6062095", "-122.3321", "8.5416", "0.1", "9999.99"] {
        assert_eq!(parse_f64(s.as_bytes()).unwrap(), s.parse::<f64>().unwrap(), "{s}");
    }
    for s in ["", "-", "+", ".", "e5", "1e", "1e+", "nan", "inf", "0x10", "1,5", "1 2", "--1", "1.2.3", "1e5e5"] {
        assert!(parse_f64(s.as_bytes()).is_none(), "{s}");
    }
}

#[test]
fn round_half_even_is_pythons() {
    for (x, want) in [(0.5, 0), (1.5, 2), (2.5, 2), (-0.5, 0), (-1.5, -2), (0.49, 0), (0.51, 1), (6.4999, 6), (-2.6, -3), (7.0, 7)] {
        assert_eq!(round_half_even(x), want, "{x}");
    }
}

// --- errors -----------------------------------------------------------------

fn gpx_with(points: &str) -> Vec<u8> {
    format!("<gpx><trk><trkseg>{points}</trkseg></trk></gpx>").into_bytes()
}

#[test]
fn the_pis_error_sentences() {
    // `at least 2 points` is the substring the Pi's own test matches.
    let one = gpx_with(r#"<trkpt lat="47.6" lon="-122.3"><ele>0</ele></trkpt>"#);
    assert_eq!(parse_gpx(&one).unwrap_err(), GpxError::TooFewPoints);
    assert!(GpxError::TooFewPoints.message().contains("at least 2 points"));
    // Two points with elevation but both inside a metre of each other.
    let same = gpx_with(
        r#"<trkpt lat="47.6" lon="-122.3"><ele>0</ele></trkpt><trkpt lat="47.6" lon="-122.3"><ele>5</ele></trkpt>"#,
    );
    assert_eq!(parse_gpx(&same).unwrap_err(), GpxError::NoSegments);
    assert_eq!(GpxError::NoSegments.message(), "No valid segments found in GPX");
    // Points without elevation do not count.
    let noele = gpx_with(r#"<trkpt lat="1" lon="1"/><trkpt lat="1.01" lon="1"><ele>3</ele></trkpt>"#);
    assert_eq!(parse_gpx(&noele).unwrap_err(), GpxError::TooFewPoints);
}

#[test]
fn malformed_documents_are_rejected() {
    let bad: &[(&[u8], GpxError)] = &[
        (b"", GpxError::Truncated),
        (b"hello", GpxError::Malformed),
        (b"<gpx>", GpxError::Truncated),
        (b"<gpx><trk></gpx>", GpxError::Malformed),
        (b"<gpx></trk>", GpxError::Malformed),
        (b"</gpx>", GpxError::Malformed),
        (b"<gpx></gpx><gpx></gpx>", GpxError::Malformed),
        (b"<gpx></gpx>junk", GpxError::Malformed),
        (b"<gpx", GpxError::Truncated),
        (b"< gpx>", GpxError::Malformed),
        (b"<gpx a=\"unterminated></gpx>", GpxError::Truncated),
        (b"<!DOCTYPE gpx [<!ENTITY a \"b\">]><gpx/>", GpxError::Dtd),
        (b"<!ENTITY a \"b\"><gpx/>", GpxError::Dtd),
        (b"<gpx><![if x]></gpx>", GpxError::Dtd),
        (b"<gpx><!-x--></gpx>", GpxError::Malformed),
        (b"<gpx><trk><trkseg><trkpt lat=\"abc\" lon=\"1\"><ele>1</ele></trkpt></trkseg></trk></gpx>", GpxError::BadPoint),
        (b"<gpx><trk><trkseg><trkpt lat=\"91\" lon=\"1\"><ele>1</ele></trkpt></trkseg></trk></gpx>", GpxError::BadPoint),
        (b"<gpx><trk><trkseg><trkpt lat=\"1\" lon=\"181\"><ele>1</ele></trkpt></trkseg></trk></gpx>", GpxError::BadPoint),
        (b"<gpx><trk><trkseg><trkpt lat=\"1\"><ele>1</ele></trkpt></trkseg></trk></gpx>", GpxError::BadPoint),
        (b"<gpx><trk><trkseg><trkpt><ele>1</ele></trkpt></trkseg></trk></gpx>", GpxError::BadPoint),
        (b"<gpx><trk><trkseg><trkpt lat=\"1\" lon=\"1\"><ele>x1</ele></trkpt></trkseg></trk></gpx>", GpxError::BadPoint),
        (b"<gpx><trk><trkseg><trkpt lat=\"1\" lon=\"1\"><ele>1e9</ele></trkpt></trkseg></trk></gpx>", GpxError::BadPoint),
        (b"<gpx><trk><trkseg><trkpt lat=\"1\" lon=\"1\"><ele>nan</ele></trkpt></trkseg></trk></gpx>", GpxError::BadPoint),
    ];
    for (doc, want) in bad {
        let got = parse_gpx(doc).err();
        assert_eq!(got, Some(*want), "{:?}", String::from_utf8_lossy(doc));
    }
}

#[test]
fn deep_nesting_is_rejected_at_the_limit() {
    let mut ok = String::new();
    for _ in 0..MAX_DEPTH {
        ok.push_str("<a>");
    }
    // MAX_DEPTH open elements are fine (they are never closed, so Truncated).
    assert_eq!(parse_gpx(ok.as_bytes()).unwrap_err(), GpxError::Truncated);
    ok.push_str("<a>");
    assert_eq!(parse_gpx(ok.as_bytes()).unwrap_err(), GpxError::TooDeep);
    // 10 MB of nesting is refused at the 25th tag, not stored.
    let mut p = GpxParser::new();
    let chunk = "<a>".repeat(10_000);
    let mut err = None;
    for _ in 0..350 {
        if let Err(e) = p.feed(chunk.as_bytes()) {
            err = Some(e);
            break;
        }
    }
    assert_eq!(err, Some(GpxError::TooDeep));
}

#[test]
fn oversized_tags_and_text_are_rejected_in_bounded_space() {
    // A trkpt start tag past ATTR_CAP.
    let long = format!(
        "<gpx><trk><trkseg><trkpt lat=\"1\" lon=\"1\" junk=\"{}\"><ele>1</ele></trkpt></trkseg></trk></gpx>",
        "x".repeat(ATTR_CAP)
    );
    assert_eq!(parse_gpx(long.as_bytes()).unwrap_err(), GpxError::TooLong);
    // An over-long <ele> text.
    let fat = format!(
        "<gpx><trk><trkseg><trkpt lat=\"1\" lon=\"1\"><ele>{}</ele></trkpt></trkseg></trk></gpx>",
        "1".repeat(NUM_CAP + 1)
    );
    assert_eq!(parse_gpx(fat.as_bytes()).unwrap_err(), GpxError::TooLong);
    // A huge attribute on a tag we do not buffer is skipped, not stored: this
    // is 3 MB of one attribute and must neither fail nor grow anything.
    let huge = format!("<gpx big=\"{}\"><trk/></gpx>", "y".repeat(3_000_000));
    assert_eq!(parse_gpx(huge.as_bytes()).unwrap_err(), GpxError::TooFewPoints);
    // A 2 MB element name never matches and costs nothing.
    let name = format!("<gpx><{n}></{n}></gpx>", n = "n".repeat(2_000_000));
    assert_eq!(parse_gpx(name.as_bytes()).unwrap_err(), GpxError::TooFewPoints);
    // A 2 MB comment, CDATA and PI.
    let blob = format!("<gpx><!--{c}--><![CDATA[{c}]]><?pi {c}?></gpx>", c = "z".repeat(2_000_000));
    assert_eq!(parse_gpx(blob.as_bytes()).unwrap_err(), GpxError::TooFewPoints);
}

#[test]
fn state_is_fixed_size() {
    // The whole parser is on the httpd task's stack; this is the figure the
    // firmware's frame assertion counts.
    assert!(core::mem::size_of::<GpxParser>() <= 1_800, "{}", core::mem::size_of::<GpxParser>());
    assert!(core::mem::size_of::<Splitter>() <= 900, "{}", core::mem::size_of::<Splitter>());
}

#[test]
fn a_long_route_is_downsampled_and_conserves_distance() {
    // 40 000 points ~ 1.1 m apart: ~44 km, a few thousand merged segments.
    let doc = route(40_000, 0.00001);
    let prog = parse_gpx(&doc).expect("parses");
    assert!(prog.len() >= 2 && prog.len() <= MAX_INTERVALS, "{}", prog.len());
    // The name carries the total distance, which compaction must conserve.
    let want_km = 39_999.0 * 0.00001_f64.to_radians() * 6_371_000.0 / 1000.0;
    let name = prog.name.as_str();
    let km: f64 = name.trim_start_matches("GPX Route (").trim_end_matches(" km)").parse().unwrap();
    assert!((km - want_km).abs() < 0.1, "{name} vs {want_km}");
    assert_eq!(prog.get(0).unwrap().name.as_str(), "Start");
    assert_eq!(prog.get(prog.len() - 1).unwrap().name.as_str(), "Finish");
    // Total duration tracks distance at 3.1 mph.
    let secs: u32 = prog.intervals().iter().map(|i| i.duration_s()).sum();
    let want = want_km * 1000.0 / (3.1 * 0.44704);
    assert!((f64::from(secs) - want).abs() / want < 0.01, "{secs} vs {want}");
}

#[test]
fn incline_is_clamped_to_the_app_range() {
    // A 100 m climb over 100 m is 100% grade; a descent is negative.
    let up = gpx_with(
        r#"<trkpt lat="40.0" lon="-105"><ele>0</ele></trkpt><trkpt lat="40.0009" lon="-105"><ele>100</ele></trkpt>"#,
    );
    let p = parse_gpx(&up).unwrap();
    assert_eq!(p.get(0).unwrap().incline.get(), 30, "15% in half-percent");
    let down = gpx_with(
        r#"<trkpt lat="40.0" lon="-105"><ele>100</ele></trkpt><trkpt lat="40.0009" lon="-105"><ele>0</ele></trkpt>"#,
    );
    assert_eq!(parse_gpx(&down).unwrap().get(0).unwrap().incline.get(), 0);
}

#[test]
fn a_prefix_and_a_bom_are_accepted() {
    let mut doc = vec![0xEF, 0xBB, 0xBF];
    doc.extend_from_slice(
        b"<?xml version=\"1.0\"?><g:gpx xmlns:g=\"x\"><g:trk><g:trkseg>\
          <g:trkpt lat=\"40\" lon=\"-105\"><g:ele>0</g:ele></g:trkpt>\
          <g:trkpt lat=\"40.002\" lon=\"-105\"><g:ele>5</g:ele></g:trkpt>\
          </g:trkseg></g:trk></g:gpx>",
    );
    assert!(parse_gpx(&doc).is_ok());
}

// --- multipart ---------------------------------------------------------------

fn multipart_body(boundary: &str, parts: &[(&str, Option<&str>, &[u8])]) -> Vec<u8> {
    let mut b = Vec::new();
    for (name, filename, data) in parts {
        b.extend_from_slice(format!("--{boundary}\r\n").as_bytes());
        match filename {
            Some(f) => b.extend_from_slice(
                format!("Content-Disposition: form-data; name=\"{name}\"; filename=\"{f}\"\r\nContent-Type: application/gpx+xml\r\n\r\n").as_bytes(),
            ),
            None => b.extend_from_slice(format!("Content-Disposition: form-data; name=\"{name}\"\r\n\r\n").as_bytes()),
        }
        b.extend_from_slice(data);
        b.extend_from_slice(b"\r\n");
    }
    b.extend_from_slice(format!("--{boundary}--\r\n").as_bytes());
    b
}

fn split(boundary: &str, body: &[u8], chunk: usize) -> Result<(Vec<u8>, String), MpError<()>> {
    let mut sp = Splitter::new(boundary.as_bytes()).expect("boundary");
    let mut out = Vec::new();
    for c in body.chunks(chunk) {
        sp.feed(c, &mut |d: &[u8]| {
            out.extend_from_slice(d);
            Ok::<(), ()>(())
        })?;
    }
    sp.finish::<()>()?;
    Ok((out, sp.filename.as_str().to_string()))
}

#[test]
fn multipart_extracts_the_file_part_at_every_chunking() {
    let data = b"<gpx>\r\n--ab\r\n-- not a delimiter \r\n--abd\r\n\r\n\r\n-\r\n--a</gpx>";
    let body = multipart_body("abc", &[("other", None, b"x"), ("file", Some("route.gpx"), data), ("late", None, b"y")]);
    for chunk in [1usize, 2, 5, 7, 64, 100_000] {
        let (got, name) = split("abc", &body, chunk).unwrap_or_else(|e| panic!("chunk {chunk}: {e:?}"));
        assert_eq!(got, data, "chunk {chunk}");
        assert_eq!(name, "route.gpx");
    }
}

#[test]
fn multipart_handles_okhttp_shape_and_a_leading_delimiter() {
    // OkHttp: boundary is a 36-char UUID, no preamble, one file part.
    let b = "d4e5f6a7-1b2c-4d3e-8f9a-0b1c2d3e4f5a";
    let body = multipart_body(b, &[("file", Some("route.gpx"), b"DATA")]);
    assert_eq!(split(b, &body, 13).unwrap().0, b"DATA");
    // A preamble is discarded.
    let mut with_pre = b"this is a preamble\r\n".to_vec();
    with_pre.extend_from_slice(&body);
    assert_eq!(split(b, &with_pre, 5).unwrap().0, b"DATA");
    // An empty file part.
    let empty = multipart_body(b, &[("file", Some("e.gpx"), b"")]);
    assert_eq!(split(b, &empty, 3).unwrap().0, b"");
}

#[test]
fn multipart_requires_a_closed_file_part() {
    let body = multipart_body("abc", &[("other", None, b"x")]);
    assert!(matches!(split("abc", &body, 9), Err(MpError::Truncated)));
    let mut cut = multipart_body("abc", &[("file", Some("a"), b"hello")]);
    cut.truncate(cut.len() - 8);
    assert!(matches!(split("abc", &cut, 9), Err(MpError::Truncated)));
    // Garbage after a delimiter.
    assert!(matches!(split("abc", b"--abcXX", 9), Err(MpError::Malformed)));
}

#[test]
fn multipart_header_and_prefix_attacks_are_bounded() {
    // Headers that never end.
    let mut hdr = b"--abc\r\n".to_vec();
    hdr.extend(core::iter::repeat_n(b'a', 100_000));
    assert!(matches!(split("abc", &hdr, 1000), Err(MpError::Malformed)));
    // A megabyte of near-delimiters: every byte restarts a candidate match.
    let boundary = "x".repeat(70);
    let mut evil = format!("--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"f\"\r\n\r\n").into_bytes();
    let near = format!("\r\n--{}", "x".repeat(69));
    for _ in 0..20_000 {
        evil.extend_from_slice(near.as_bytes());
        evil.push(b'!');
    }
    evil.extend_from_slice(format!("\r\n--{boundary}--\r\n").as_bytes());
    let started = std::time::Instant::now();
    let (got, _) = split(&boundary, &evil, 997).unwrap();
    assert_eq!(got.len(), 20_000 * (near.len() + 1));
    assert!(started.elapsed().as_secs() < 5, "KMP must keep this linear");
}

#[test]
fn boundaries_and_content_types() {
    let ct = |s: &str| boundary_from_content_type(s.as_bytes()).map(|b| String::from_utf8(b.to_vec()).unwrap());
    assert_eq!(ct("multipart/form-data; boundary=abc123"), Some("abc123".into()));
    assert_eq!(ct("Multipart/Form-Data;boundary=\"a b\""), Some("a b".into()));
    assert_eq!(ct("multipart/form-data; charset=utf-8; boundary=\"q\""), Some("q".into()));
    assert_eq!(ct("multipart/form-data"), None);
    assert_eq!(ct("multipart/form-data; boundary="), None);
    assert_eq!(ct("application/json; boundary=abc"), None);
    assert_eq!(ct("multipart/mixed; boundary=abc"), None);
    assert_eq!(ct("multipart/form-datax; boundary=abc"), None);
    assert_eq!(ct(&format!("multipart/form-data; boundary={}", "b".repeat(71))), None);
    assert!(ct(&format!("multipart/form-data; boundary={}", "b".repeat(70))).is_some());
    assert!(Splitter::new(b"").is_none());
    assert!(Splitter::new(b"a\r\nb").is_none());
}

// --- codex review findings ---------------------------------------------------

#[test]
fn cdata_cannot_hide_digits_from_the_elevation_cap() {
    // `<ele>1<![CDATA[23]]></ele>` read as `1`, and 41 digits of CDATA slipped
    // past NUM_CAP. CDATA inside <ele> is refused outright.
    let doc = |inner: &str| {
        format!(
            "<gpx><trk><trkseg><trkpt lat=\"1\" lon=\"1\"><ele>{inner}</ele></trkpt></trkseg></trk></gpx>"
        )
    };
    assert_eq!(parse_gpx(doc("1<![CDATA[23]]>").as_bytes()).unwrap_err(), GpxError::Malformed);
    let long = format!("1<![CDATA[{}]]>", "9".repeat(41));
    assert_eq!(parse_gpx(doc(&long).as_bytes()).unwrap_err(), GpxError::Malformed);
    // CDATA elsewhere (a name, an extension) is still fine.
    let ok = "<gpx><metadata><name><![CDATA[a]]></name></metadata></gpx>";
    assert_eq!(parse_gpx(ok.as_bytes()).unwrap_err(), GpxError::TooFewPoints);
}

#[test]
fn an_empty_element_cannot_exceed_the_depth_limit() {
    let mut doc = String::new();
    for _ in 0..MAX_DEPTH {
        doc.push_str("<a>");
    }
    doc.push_str("<x/>");
    assert_eq!(parse_gpx(doc.as_bytes()).unwrap_err(), GpxError::TooDeep);
    // One level shallower the same empty element is fine.
    let mut ok = String::new();
    for _ in 0..MAX_DEPTH - 1 {
        ok.push_str("<a>");
    }
    ok.push_str("<x/>");
    assert_eq!(parse_gpx(ok.as_bytes()).unwrap_err(), GpxError::Truncated);
}

#[test]
fn rounding_a_saturated_distance_does_not_overflow() {
    assert_eq!(round_half_even(f64::MAX), round_half_even(1e15));
    assert_eq!(round_half_even(-f64::MAX), round_half_even(-1e15));
    let _ = round_half_even(9.3e18); // past i64::MAX after the float cast
}

#[test]
fn absurd_exponents_cost_a_bounded_number_of_steps() {
    assert_eq!(parse_f64(b"1e-99999999"), Some(0.0));
    assert!(parse_f64(b"1e99999999").unwrap() > 1e100);
    assert_eq!(parse_f64(b"0e99999999"), Some(0.0));
}

#[test]
fn the_largest_upload_parses_in_bounded_cpu() {
    // The densest legal file: 256 KB of back-to-back points, alternating
    // coordinates so every point is a full haversine + merge step.
    let mut doc = String::from("<gpx><trk><trkseg>");
    let mut i = 0u32;
    while doc.len() < 256 * 1024 {
        let lat = 40.0 + f64::from(i % 2) * 0.01;
        doc.push_str(&format!("<trkpt lat=\"{lat:.2}\" lon=\"-105.1\"><ele>{}</ele></trkpt>", i % 90));
        i += 1;
    }
    doc.push_str("</trkseg></trk></gpx>");
    let started = std::time::Instant::now();
    let prog = parse_gpx(doc.as_bytes()).unwrap();
    let took = started.elapsed();
    assert!(prog.len() <= MAX_INTERVALS);
    // Debug build on a laptop; the device is ~50x slower per instruction and
    // the whole read is spread across the 2.5 s body deadline, so this is the
    // order-of-magnitude check, not a promise.
    assert!(took.as_secs_f64() < 5.0, "{took:?} for {} points", i);
    eprintln!("256 KB / {i} points parsed in {took:?}");
}
