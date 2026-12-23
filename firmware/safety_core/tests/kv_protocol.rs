//! KV protocol tests.

use safety_core::kv::*;
use safety_core::units::{InclineHalfPct, SpeedTenths};

fn tenths(v: i32) -> SpeedTenths {
    SpeedTenths::new(v)
}
fn half(v: i32) -> InclineHalfPct {
    InclineHalfPct::new(v)
}

// ── kv_parse ────────────────────────────────────────────────────────

#[test]
fn kv_parse_basic_key_value_pair() {
    let data = b"[hmph:78]";
    let mut pairs = [KvPair::empty(); 4];
    let r = kv_parse(data, &mut pairs);

    assert_eq!(r.n, 1);
    assert_eq!(pairs[0].key, *"hmph");
    assert_eq!(pairs[0].value, *"78");
    assert_eq!(r.consumed, 9);
}

#[test]
fn kv_parse_bare_key_without_value() {
    let data = b"[amps]";
    let mut pairs = [KvPair::empty(); 4];
    let r = kv_parse(data, &mut pairs);

    assert_eq!(r.n, 1);
    assert_eq!(pairs[0].key, *"amps");
    assert_eq!(pairs[0].value, *"");
}

#[test]
fn kv_parse_multiple_pairs_with_0xff_delimiter() {
    let data = b"[inc:5]\xff[hmph:78]\xff";
    let mut pairs = [KvPair::empty(); 4];
    let r = kv_parse(data, &mut pairs);

    assert_eq!(r.n, 2);
    assert_eq!(pairs[0].key, *"inc");
    assert_eq!(pairs[0].value, *"5");
    assert_eq!(pairs[1].key, *"hmph");
    assert_eq!(pairs[1].value, *"78");
}

#[test]
fn kv_parse_skips_0x00_and_0xff_delimiters() {
    let data = [0xFFu8, 0x00, b'[', b'k', b':', b'v', b']', 0xFF, 0x00];
    let mut pairs = [KvPair::empty(); 4];
    let r = kv_parse(&data, &mut pairs);

    assert_eq!(r.n, 1);
    assert_eq!(pairs[0].key, *"k");
    assert_eq!(pairs[0].value, *"v");
}

#[test]
fn kv_parse_incomplete_frame_preserves_bytes() {
    let data = b"[hmph:7"; // no closing bracket
    let mut pairs = [KvPair::empty(); 4];
    let r = kv_parse(data, &mut pairs);

    assert_eq!(r.n, 0);
    assert!(r.consumed < data.len()); // not all consumed
}

#[test]
fn kv_parse_rejects_non_printable_content() {
    let data = [b'[', b'k', b':', 0x01, b']'];
    let mut pairs = [KvPair::empty(); 4];
    let r = kv_parse(&data, &mut pairs);

    assert_eq!(r.n, 0);
}

#[test]
fn kv_parse_max_pairs_limit_respected() {
    let data = b"[a:1][b:2][c:3]";
    let mut pairs = [KvPair::empty(); 2];
    let r = kv_parse(data, &mut pairs);

    assert_eq!(r.n, 2);
    assert_eq!(pairs[0].key, *"a");
    assert_eq!(pairs[1].key, *"b");
}

#[test]
fn kv_parse_empty_input() {
    let mut pairs = [KvPair::empty(); 4];
    let r = kv_parse(&[], &mut pairs);

    assert_eq!(r.n, 0);
    assert_eq!(r.consumed, 0);
}

#[test]
fn kv_parse_garbage_between_valid_frames() {
    let data = b"xyz[a:1]garbage[b:2]";
    let mut pairs = [KvPair::empty(); 4];
    let r = kv_parse(data, &mut pairs);

    assert_eq!(r.n, 2);
    assert_eq!(pairs[0].key, *"a");
    assert_eq!(pairs[1].key, *"b");
}

// ── kv_build ────────────────────────────────────────────────────────

#[test]
fn kv_build_key_with_value() {
    let result = kv_build("inc", "5").expect("fits");

    assert_eq!(result.len(), 8); // "[inc:5]" (7) + 0xFF (1)
    assert_eq!(&result.as_bytes()[..7], b"[inc:5]");
    assert_eq!(result.as_bytes()[7], 0xFF);
}

#[test]
fn kv_build_bare_key() {
    let result = kv_build("amps", "").expect("fits");

    assert_eq!(result.len(), 7); // "[amps]" + 0xFF
    assert_eq!(&result.as_bytes()[..6], b"[amps]");
    assert_eq!(result.as_bytes()[6], 0xFF);
}

#[test]
fn kv_build_empty_value_treated_as_bare_key() {
    let result = kv_build("amps", "").expect("fits");

    assert_eq!(result.len(), 7);
    assert_eq!(&result.as_bytes()[..6], b"[amps]");
    assert_eq!(result.as_bytes()[6], 0xFF);
}

// ── speed hex ───────────────────────────────────────────────────────

#[test]
fn encode_speed_hex_1_2_mph_12_tenths_120_hundredths_0x78() {
    assert_eq!(encode_speed_hex(tenths(12)), *"78");
}

#[test]
fn encode_speed_hex_12_0_mph_120_tenths_1200_hundredths_0x4b0() {
    assert_eq!(encode_speed_hex(tenths(120)), *"4B0"); // uppercase
}

#[test]
fn encode_speed_hex_0_mph() {
    assert_eq!(encode_speed_hex(tenths(0)), *"0");
}

#[test]
fn decode_speed_hex_78_12_tenths_1_2_mph() {
    assert_eq!(decode_speed_hex("78"), Some(tenths(12)));
}

#[test]
fn decode_speed_hex_4b0_120_tenths_12_0_mph() {
    assert_eq!(decode_speed_hex("4B0"), Some(tenths(120)));
}

#[test]
fn decode_speed_hex_0_0() {
    assert_eq!(decode_speed_hex("0"), Some(tenths(0)));
}

#[test]
fn decode_speed_hex_empty_string_1() {
    // Failure is a `None`.
    assert_eq!(decode_speed_hex(""), None);
}

#[test]
fn encode_decode_round_trip() {
    for t in 0..=120 {
        let enc = encode_speed_hex(tenths(t));
        assert_eq!(decode_speed_hex(enc.as_str()), Some(tenths(t)), "t={t}");
    }
}

// ── incline hex ─────────────────────────────────────────────────────

#[test]
fn encode_incline_hex_0_half_pct_0_0x0() {
    assert_eq!(encode_incline_hex(half(0)), *"0");
}

#[test]
fn encode_incline_hex_10_half_pct_5_0xa() {
    assert_eq!(encode_incline_hex(half(10)), *"A");
}

#[test]
fn encode_incline_hex_30_half_pct_15_0x1e() {
    assert_eq!(encode_incline_hex(half(30)), *"1E");
}

#[test]
fn encode_incline_hex_14_half_pct_7_0xe() {
    assert_eq!(encode_incline_hex(half(14)), *"E");
}

#[test]
fn encode_incline_hex_1_half_pct_0_5_0x1() {
    assert_eq!(encode_incline_hex(half(1)), *"1");
}

#[test]
fn decode_incline_hex_a_10_half_pct_5() {
    assert_eq!(decode_incline_hex("A"), Some(half(10)));
}

#[test]
fn decode_incline_hex_1e_30_half_pct_15() {
    assert_eq!(decode_incline_hex("1E"), Some(half(30)));
}

#[test]
fn decode_incline_hex_0_0_half_pct() {
    assert_eq!(decode_incline_hex("0"), Some(half(0)));
}

#[test]
fn decode_incline_hex_1_1_half_pct_0_5() {
    assert_eq!(decode_incline_hex("1"), Some(half(1)));
}

#[test]
fn decode_incline_hex_b_11_half_pct_5_5() {
    assert_eq!(decode_incline_hex("B"), Some(half(11)));
}

#[test]
fn decode_incline_hex_empty_string_1() {
    assert_eq!(decode_incline_hex(""), None);
}

#[test]
fn encode_decode_incline_round_trip_half_pct() {
    for hp in 0..=198 {
        let enc = encode_incline_hex(half(hp));
        assert_eq!(decode_incline_hex(enc.as_str()), Some(half(hp)), "hp={hp}");
    }
}

// ── overflow guards ─────────────────────────────────────────────────

#[test]
fn decode_speed_hex_huge_value_returns_1() {
    assert_eq!(decode_speed_hex("FFFFFFFF"), None);
    assert_eq!(decode_speed_hex("FFFFFFFFFFFFFFFF"), None); // len > 10
    assert_eq!(decode_speed_hex("10000"), None); // 65536 > 5000 cap
}

#[test]
fn decode_incline_hex_huge_value_returns_1() {
    assert_eq!(decode_incline_hex("FFFFFFFF"), None);
    assert_eq!(decode_incline_hex("FFFFFFFFFFFFFFFF"), None); // len > 10
    assert_eq!(decode_incline_hex("1000"), None); // 4096 > 500 cap
}
