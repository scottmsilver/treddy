//! The two console parsers over recorded traffic from a real Precor 9.31.
//!
//! `fixtures/captures/*.bin` are the raw pin-6 (console) and pin-3 (motor) bytes
//! of `firmware/captures/try*.csv` (regenerate: `tools/dump_capture_fixtures.py`).
//! A streaming parser goes wrong at chunk boundaries, so each recording is
//! replayed whole and in many chunk sizes, and the result must never change.

use safety_core::kv::{kv_parse, KvPair};
use safety_core::safety::controller::SafetyController;
use safety_core::units::Micros;

/// (file, bytes, `[key:value]` pairs in it)
const CAPTURES: [(&str, &[u8], usize); 6] = [
    ("try3.console", include_bytes!("fixtures/captures/try3.console.bin"), 763),
    ("try3.motor", include_bytes!("fixtures/captures/try3.motor.bin"), 654),
    ("try5.console", include_bytes!("fixtures/captures/try5.console.bin"), 1148),
    ("try5.motor", include_bytes!("fixtures/captures/try5.motor.bin"), 984),
    ("try6.console", include_bytes!("fixtures/captures/try6.console.bin"), 1414),
    ("try6.motor", include_bytes!("fixtures/captures/try6.motor.bin"), 1212),
];

/// Fixed sizes around the 64-byte field buffer, then two uneven splits.
fn chunkings(data: &[u8]) -> Vec<Vec<&[u8]>> {
    let mut all: Vec<Vec<&[u8]>> =
        [1, 3, 63, 64, 65, 512].iter().map(|&n| data.chunks(n).collect()).collect();
    for mut seed in [7usize, 41] {
        let (mut rest, mut split) = (data, Vec::new());
        while !rest.is_empty() {
            seed = (seed * 1_103 + 12_345) % 65_536;
            let (head, tail) = rest.split_at((1 + seed % 70).min(rest.len()));
            split.push(head);
            rest = tail;
        }
        all.push(split);
    }
    all
}

/// What the firmware's `SerialReader` does: append, parse, keep the rest.
fn parse_stream(chunks: &[&[u8]]) -> (Vec<(String, String)>, Vec<u8>) {
    let (mut buf, mut pairs) = (Vec::new(), Vec::new());
    for chunk in chunks.iter().copied().chain(std::iter::repeat(&[][..])) {
        buf.extend_from_slice(chunk);
        let mut out = [KvPair::empty(); 32];
        let r = kv_parse(&buf, &mut out);
        for p in &out[..r.n] {
            pairs.push((p.key.as_str().to_string(), p.value.as_str().to_string()));
        }
        buf.drain(..r.consumed);
        if chunk.is_empty() && r.consumed == 0 {
            return (pairs, buf);
        }
    }
    unreachable!()
}

#[test]
fn recorded_traffic_parses_the_same_however_it_is_chunked() {
    for (name, data, expected) in CAPTURES {
        let whole = parse_stream(&[data]);
        assert_eq!(whole.0.len(), expected, "{name}");
        for (i, chunks) in chunkings(data).iter().enumerate() {
            assert_eq!(parse_stream(chunks), whole, "{name}, chunking {i}");
        }
    }
}

#[test]
fn recorded_console_traffic_counts_the_same_frames_however_it_is_chunked() {
    let frames = |chunks: &[&[u8]]| -> usize {
        let mut c = SafetyController::new();
        chunks
            .iter()
            .enumerate()
            .map(|(i, chunk)| c.observe_console_bytes(chunk, Micros::new(i as i64 * 1_000)) as usize)
            .sum()
    };
    for (name, data, _) in CAPTURES {
        let whole = frames(&[data]);
        assert!(whole > 100, "{name}: only {whole} frames");
        for (i, chunks) in chunkings(data).iter().enumerate() {
            assert_eq!(frames(chunks), whole, "{name}, chunking {i}");
        }
    }
}
