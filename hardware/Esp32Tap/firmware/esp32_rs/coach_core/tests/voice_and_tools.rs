//! Pi-parity WP-F: the voice surface (`GET /api/config`, `POST /api/tool`,
//! `POST /api/voice/extract-intent`), `load_workout`, and the richer device
//! context. Everything here that decides something is host-testable, so the
//! firmware half only moves bytes.

use coach_core::json;
use coach_core::prompt::{CHAT_SYSTEM, EXTRACT_SYSTEM, TOOL_DECLARATIONS};
use coach_core::render;
use coach_core::req;
use coach_core::stale::needs_fresh_epoch;
use coach_core::state::{self, Running, Snapshot};
use coach_core::token;
use coach_core::tool::{call_from_request, describe, validate, Action, Reject};
use safety_core::FixedStr;

// ---------------------------------------------------------------------------
// A tiny strict JSON checker. The crate has no dev-dependencies on purpose; a
// recursive descent over the grammar is enough to say "a client can decode
// this" without pulling serde into a no_std crate's test build.
// ---------------------------------------------------------------------------

fn valid_json(s: &str) -> bool {
    fn ws(b: &[u8], i: &mut usize) {
        while *i < b.len() && matches!(b[*i], b' ' | b'\n' | b'\r' | b'\t') {
            *i += 1;
        }
    }
    fn string(b: &[u8], i: &mut usize) -> bool {
        if *i >= b.len() || b[*i] != b'"' {
            return false;
        }
        *i += 1;
        while *i < b.len() {
            match b[*i] {
                b'"' => {
                    *i += 1;
                    return true;
                }
                b'\\' => *i += 2,
                c if c < 0x20 => return false,
                _ => *i += 1,
            }
        }
        false
    }
    fn value(b: &[u8], i: &mut usize, depth: usize) -> bool {
        if depth > 32 {
            return false;
        }
        ws(b, i);
        if *i >= b.len() {
            return false;
        }
        match b[*i] {
            b'{' => {
                *i += 1;
                ws(b, i);
                if *i < b.len() && b[*i] == b'}' {
                    *i += 1;
                    return true;
                }
                loop {
                    ws(b, i);
                    if !string(b, i) {
                        return false;
                    }
                    ws(b, i);
                    if *i >= b.len() || b[*i] != b':' {
                        return false;
                    }
                    *i += 1;
                    if !value(b, i, depth + 1) {
                        return false;
                    }
                    ws(b, i);
                    if *i < b.len() && b[*i] == b',' {
                        *i += 1;
                        continue;
                    }
                    if *i < b.len() && b[*i] == b'}' {
                        *i += 1;
                        return true;
                    }
                    return false;
                }
            }
            b'[' => {
                *i += 1;
                ws(b, i);
                if *i < b.len() && b[*i] == b']' {
                    *i += 1;
                    return true;
                }
                loop {
                    if !value(b, i, depth + 1) {
                        return false;
                    }
                    ws(b, i);
                    if *i < b.len() && b[*i] == b',' {
                        *i += 1;
                        continue;
                    }
                    if *i < b.len() && b[*i] == b']' {
                        *i += 1;
                        return true;
                    }
                    return false;
                }
            }
            b'"' => string(b, i),
            b't' if b[*i..].starts_with(b"true") => {
                *i += 4;
                true
            }
            b'f' if b[*i..].starts_with(b"false") => {
                *i += 5;
                true
            }
            b'n' if b[*i..].starts_with(b"null") => {
                *i += 4;
                true
            }
            b'-' | b'0'..=b'9' => {
                *i += 1;
                while *i < b.len() && matches!(b[*i], b'0'..=b'9' | b'.' | b'e' | b'E' | b'+' | b'-') {
                    *i += 1;
                }
                true
            }
            _ => false,
        }
    }
    let b = s.as_bytes();
    let mut i = 0;
    if !value(b, &mut i, 0) {
        return false;
    }
    ws(b, &mut i);
    i == b.len()
}

// ---------------------------------------------------------------------------
// Review round 1 (codex)
// ---------------------------------------------------------------------------

#[test]
fn a_call_with_no_args_member_renders_as_empty_args_not_a_hole() {
    // `{"functionCall":{"name":"stop_treadmill"}}` — no `args` at all. The
    // call is intact (it names a tool and nothing was cut), so it runs; its
    // transcript entry must still be valid JSON.
    let mut c = coach_core::ToolCall::new();
    c.name = FixedStr::from_str_truncating("stop_treadmill");
    assert!(c.is_intact());
    let mut a = render::Actions::new();
    a.push_call(&c, "treadmill stopped");
    let arr = format!("[{}]", a.as_str());
    assert!(valid_json(&arr), "{arr}");
    assert!(arr.contains(r#""args":{}"#), "{arr}");
}

#[test]
fn a_tool_request_cut_off_after_its_args_is_refused() {
    // Both members are complete, but the envelope never closed: a cut-off
    // request is not a smaller request, so it does not move the belt.
    assert_eq!(
        call_from_request(br#"{"name":"set_speed","args":{"mph":3}"#).err(),
        Some(Reject::Damaged)
    );
    assert_eq!(
        call_from_request(br#"{"name":"set_speed","args":{"mph":3}} trailing"#).err(),
        Some(Reject::Damaged)
    );
    assert!(call_from_request(b" {\"name\":\"set_speed\",\"args\":{\"mph\":3}}\r\n").is_ok());
    // Brackets must MATCH, not merely balance: `{...]` is not an object.
    assert_eq!(
        call_from_request(br#"{"name":"set_speed","args":{"mph":3]}"#).err(),
        Some(Reject::Damaged)
    );
    assert!(!json::is_complete_object(br#"{"a":[1}]"#));
}

#[test]
fn a_call_the_voice_assistant_already_made_is_recognised() {
    assert!(req::is_listed("set_speed, skip_interval", "skip_interval"));
    assert!(req::is_listed("set_speed, skip_interval", "set_speed"));
    assert!(!req::is_listed("set_speed, skip_interval", "speed"));
    assert!(!req::is_listed("set_speed_v2", "set_speed"));
    assert!(!req::is_listed("", "set_speed"));
    assert!(!req::is_listed("set_speed", ""));
}

#[test]
fn a_reused_actions_buffer_clears_to_an_empty_array() {
    let mut a = render::Actions::new();
    a.push("set_speed", None, "speed set to 3.0 mph");
    assert!(!a.is_empty());
    a.clear();
    assert!(a.is_empty());
    a.push("stop_treadmill", None, "treadmill stopped");
    assert!(valid_json(&format!("[{}]", a.as_str())));
    assert!(!a.as_str().starts_with(','), "no separator left from before the clear");
}

#[test]
fn the_checker_itself_rejects_what_it_should() {
    assert!(valid_json(r#"{"a":[1,"x",{"b":null}],"c":true}"#));
    assert!(!valid_json(r#"{"a":1"#));
    assert!(!valid_json(r#"{"a":"x" "b":1}"#));
    assert!(!valid_json("{\"a\":\"\x01\"}"));
}

// ---------------------------------------------------------------------------
// load_workout (gap #28)
// ---------------------------------------------------------------------------

fn call(name: &str, args: &str) -> coach_core::ToolCall {
    let mut c = coach_core::ToolCall::new();
    c.name = FixedStr::from_str_truncating(name);
    c.args = FixedStr::from_str_truncating(args);
    c
}

#[test]
fn load_workout_is_a_tool_the_device_now_has() {
    let a = validate(&call("load_workout", r#"{"id":"w-17"}"#)).expect("load_workout");
    match a {
        // The Pi's default: load AND start.
        Action::LoadWorkout { id, start } => {
            assert_eq!(id.as_str(), "w-17");
            assert!(start, "the Pi's load_workout starts by default");
        }
        other => panic!("{other:?}"),
    }
    let a = validate(&call("load_workout", r#"{"id":"w-17","start":false}"#)).unwrap();
    assert_eq!(
        a,
        Action::LoadWorkout {
            id: FixedStr::from_str_truncating("w-17"),
            start: false
        }
    );
    // A model that says `name` instead of `id` is understood (Postel).
    let a = validate(&call("load_workout", r#"{"name":"Hills"}"#)).unwrap();
    assert!(matches!(a, Action::LoadWorkout { id, .. } if id.as_str() == "Hills"));
}

#[test]
fn load_workout_without_an_id_is_refused_not_guessed() {
    assert_eq!(
        validate(&call("load_workout", "{}")),
        Err(Reject::MissingArg)
    );
}

#[test]
fn an_unreadable_start_flag_does_not_start_the_belt() {
    // Anything but a clear `true` is NOT permission to move the belt.
    for args in [r#"{"id":"a","start":"maybe"}"#, r#"{"id":"a","start":1}"#] {
        match validate(&call("load_workout", args)).unwrap() {
            Action::LoadWorkout { start, .. } => assert!(!start, "{args}"),
            other => panic!("{other:?}"),
        }
    }
    match validate(&call("load_workout", r#"{"id":"a","start":"true"}"#)).unwrap() {
        Action::LoadWorkout { start, .. } => assert!(start),
        other => panic!("{other:?}"),
    }
}

#[test]
fn a_load_that_starts_needs_a_fresh_epoch_and_a_plain_load_does_not() {
    let start = Action::LoadWorkout {
        id: FixedStr::from_str_truncating("a"),
        start: true,
    };
    let plain = Action::LoadWorkout {
        id: FixedStr::from_str_truncating("a"),
        start: false,
    };
    assert!(needs_fresh_epoch(&start), "a start after a Stop would restart the belt");
    assert!(!needs_fresh_epoch(&plain), "loading only replaces the program");
}

#[test]
fn load_workout_is_described_and_declared() {
    let mut out = FixedStr::<96>::new();
    describe(
        &Action::LoadWorkout {
            id: FixedStr::from_str_truncating("a"),
            start: true,
        },
        &mut out,
    );
    assert_eq!(out.as_str(), "workout loaded and started");
    describe(
        &Action::LoadWorkout {
            id: FixedStr::from_str_truncating("a"),
            start: false,
        },
        &mut out,
    );
    assert_eq!(out.as_str(), "workout loaded, not started");
    assert!(TOOL_DECLARATIONS.contains(r#""name":"load_workout""#));
    // The prompt no longer tells the model saved workouts are out of reach.
    assert!(!CHAT_SYSTEM.contains("saved workouts or any query tool"));
}

// ---------------------------------------------------------------------------
// POST /api/tool (gap #6)
// ---------------------------------------------------------------------------

#[test]
fn a_tool_request_becomes_the_same_call_a_model_reply_would() {
    let c = call_from_request(br#"{"name":"set_speed","args":{"mph":3.5},"context":"user said faster"}"#)
        .expect("parse");
    assert_eq!(c.name.as_str(), "set_speed");
    assert!(c.is_intact());
    // And through the ONE gate, with its clamp.
    assert_eq!(
        validate(&c),
        Ok(Action::SetSpeed(safety_core::units::SpeedTenths::new(35)))
    );
    let c = call_from_request(br#"{"args":{"mph":999},"name":"set_speed"}"#).unwrap();
    assert_eq!(
        validate(&c),
        Ok(Action::SetSpeed(safety_core::units::SpeedTenths::new(120))),
        "out of range still CLAMPS (owner decision #4)"
    );
}

#[test]
fn a_tool_request_without_args_is_a_call_with_no_arguments() {
    let c = call_from_request(br#"{"name":"stop_treadmill"}"#).unwrap();
    assert_eq!(c.args.as_str(), "{}");
    assert_eq!(validate(&c), Ok(Action::StopTreadmill));
}

#[test]
fn only_the_top_level_members_of_a_tool_request_count() {
    // `args`/`name` nested inside `context` or another member are DATA.
    let c = call_from_request(
        br#"{"meta":{"name":"set_speed","args":{"mph":12}},"name":"pause_program","args":{}}"#,
    )
    .unwrap();
    assert_eq!(c.name.as_str(), "pause_program");
    assert_eq!(c.args.as_str(), "{}");
    let c = call_from_request(br#"{"context":"\"name\":\"set_speed\"","name":"skip_interval"}"#)
        .unwrap();
    assert_eq!(c.name.as_str(), "skip_interval");
}

#[test]
fn a_malformed_tool_request_is_refused() {
    assert_eq!(call_from_request(br#"{"args":{}}"#).err(), Some(Reject::MissingArg));
    assert_eq!(call_from_request(b"not json").err(), Some(Reject::MissingArg));
    assert_eq!(
        call_from_request(br#"{"name":"set_speed","args":[1]}"#).err(),
        Some(Reject::Damaged),
        "args must be an object"
    );
    assert_eq!(
        call_from_request(br#"{"name":"set_speed","args":{"mph":3"#).err(),
        Some(Reject::Damaged),
        "an unterminated object is not a smaller request"
    );
    let mut big = String::from(r#"{"name":"generate_workout","args":{"description":""#);
    big.push_str(&"x".repeat(400));
    big.push_str(r#""}}"#);
    assert_eq!(
        call_from_request(big.as_bytes()).err(),
        Some(Reject::Damaged),
        "an argument object over ARGS_BYTES is refused, not truncated"
    );
}

#[test]
fn the_top_level_scanner_is_total() {
    // Every prefix of a valid body, and assorted garbage: no panic, and a
    // member is only reported when its value is complete.
    let body = br#"{"name":"set_speed","args":{"mph":"3\"}"},"x":[1,{"y":2}]}"#;
    for n in 0..=body.len() {
        let _ = json::top_member(&body[..n], b"args");
        let _ = call_from_request(&body[..n]);
    }
    for junk in [&b"{{{{"[..], b"}}}}", b"\"\\", b"{\"a\":", b"[", b"{\"a\"}"] {
        assert!(json::top_member(junk, b"a").is_none());
    }
    let v = json::top_member(body, b"args").unwrap();
    assert_eq!(&body[v.0..v.1], br#"{"mph":"3\"}"}"#);
}

// ---------------------------------------------------------------------------
// GET /api/config (gap #5): the ephemeral Live token
// ---------------------------------------------------------------------------

#[test]
fn a_minted_token_is_read_strictly() {
    let mut t = FixedStr::<{ token::TOKEN_BYTES }>::new();
    assert!(token::parse_token(br#"{"name":"auth_tokens/abc-DEF_123.x"}"#, &mut t));
    assert_eq!(t.as_str(), "auth_tokens/abc-DEF_123.x");
    // Anything that is not plainly a token is not one: it goes into a JSON
    // body verbatim, so it is VALIDATED, not repaired.
    for bad in [
        &br#"{"name":"auth_tokens/a\"b"}"#[..],
        br#"{"name":"auth_tokens/"}"#,
        br#"{"name":"models/x"}"#,
        br#"{"name":42}"#,
        br#"{"error":{"name":"auth_tokens/x"}}"#,
        br#"{"name":"auth_tokens/a b"}"#,
        b"",
    ] {
        t.clear();
        assert!(!token::parse_token(bad, &mut t), "{}", String::from_utf8_lossy(bad));
        assert!(t.is_empty());
    }
    let long = format!(r#"{{"name":"auth_tokens/{}"}}"#, "a".repeat(token::TOKEN_BYTES));
    assert!(!token::parse_token(long.as_bytes(), &mut t), "over-long is refused, not cut");
}

#[test]
fn the_token_endpoint_is_the_chat_endpoints_origin() {
    let mut u = FixedStr::<192>::new();
    assert!(token::endpoint_for(
        "https://generativelanguage.googleapis.com/v1beta/models/m:generateContent",
        &mut u
    ));
    assert_eq!(
        u.as_str(),
        "https://generativelanguage.googleapis.com/v1alpha/auth_tokens"
    );
    assert!(token::endpoint_for("http://10.0.2.2:4321/plain", &mut u));
    assert_eq!(u.as_str(), "http://10.0.2.2:4321/v1alpha/auth_tokens");
    assert!(!token::endpoint_for("ftp://x/y", &mut u));
    assert!(!token::endpoint_for("https://", &mut u));
}

#[test]
fn the_config_body_is_json_in_the_pi_shape_and_never_the_key() {
    let mut out = FixedStr::<{ render::CONFIG_BYTES }>::new();
    render::config(&mut out, "auth_tokens/t1", false, "chat-m", "live-m", "Kore");
    let s = out.as_str();
    assert!(valid_json(s), "{s}");
    assert!(s.contains(r#""gemini_api_key":"auth_tokens/t1""#));
    assert!(s.contains(r#""gemini_model":"chat-m""#));
    assert!(s.contains(r#""gemini_live_model":"live-m""#));
    assert!(s.contains(r#""gemini_voice":"Kore""#));
    // `[{functionDeclarations:[...]}]`, which is what GeminiLiveClient unwraps.
    assert!(s.contains(r#""tools":[{"functionDeclarations":["#), "{s}");
    assert!(s.contains(r#""system_prompt":"You are a warm"#));
    assert!(s.contains(r#""token_pending":false"#));
    render::config(&mut out, "", true, "c", "l", "v");
    assert!(valid_json(out.as_str()));
    assert!(out.as_str().contains(r#""gemini_api_key":"""#));
    assert!(out.as_str().contains(r#""token_pending":true"#));
}

#[test]
fn the_config_body_fits_at_full_width() {
    let tok = format!("auth_tokens/{}", "a".repeat(token::TOKEN_BYTES - 13));
    let mut out = FixedStr::<{ render::CONFIG_BYTES }>::new();
    render::config(&mut out, &tok, false, &"m".repeat(64), &"l".repeat(64), &"v".repeat(32));
    assert!(valid_json(out.as_str()), "a saturated FixedStr is invalid JSON");
}

#[test]
fn the_offboarded_config_body_is_valid_json_with_offboarded_flags() {
    let mut out = FixedStr::<{ render::CONFIG_BYTES }>::new();
    render::config_offboarded(&mut out, "gemini-2.5-flash", "gemini-3.1-flash-live-preview", "Kore");
    let s = out.as_str();
    assert!(valid_json(s), "{s}");
    assert!(s.contains(r#""gemini_api_key":"""#));
    assert!(s.contains(r#""has_token":false"#));
    assert!(s.contains(r#""token_pending":false"#));
    assert!(s.contains(r#""coach_offboarded":true"#));
    assert!(s.contains(r#""tools":[{"functionDeclarations":["#));
    assert!(s.contains(r#""system_prompt":"You are a warm"#));
}

// ---------------------------------------------------------------------------
// POST /api/voice/extract-intent (gap #26)
// ---------------------------------------------------------------------------

#[test]
fn the_extract_request_carries_the_text_the_exclusions_and_the_tools() {
    let mut buf = [0u8; req::REQ_BYTES];
    let n = req::build_extract(&mut buf, "OK, I'll bump you to 3.5 mph", "set_incline").unwrap();
    let s = core::str::from_utf8(&buf[..n]).unwrap();
    assert!(valid_json(s), "{s}");
    assert!(s.contains(EXTRACT_SYSTEM));
    assert!(s.contains("bump you to 3.5 mph"));
    assert!(s.contains("ALREADY executed"));
    assert!(s.contains("set_incline"));
    assert!(s.contains(r#""functionDeclarations""#));
    // No exclusions: the sentence is absent rather than empty.
    let n = req::build_extract(&mut buf, "speeding up", "").unwrap();
    let s = core::str::from_utf8(&buf[..n]).unwrap();
    assert!(!s.contains("ALREADY executed"));
}

#[test]
fn hostile_extract_text_cannot_reshape_the_request() {
    let mut buf = [0u8; req::REQ_BYTES];
    let text = "\"}]}],\"tools\":[],\"x\":\"\\\n";
    let n = req::build_extract(&mut buf, text, "a\"b").unwrap();
    assert!(valid_json(core::str::from_utf8(&buf[..n]).unwrap()));
    let worst = "x".repeat(req::JOB_BYTES);
    let already = "y".repeat(req::ALREADY_BYTES);
    assert!(req::build_extract(&mut buf, &worst, &already).is_some(), "worst case fits");
}

#[test]
fn a_long_narration_is_cut_to_the_job_cap_and_sanitised_not_refused() {
    let mut out = FixedStr::<{ req::JOB_BYTES }>::new();
    let long = format!(r#"{{"text":"{}","already_executed":[]}}"#, "a".repeat(2000));
    assert!(json::string_member(long.as_bytes(), b"text", &mut out));
    assert_eq!(out.len(), req::JOB_BYTES);
    assert!(json::string_member(br#"{"text":"say \"go\"\n"}"#, b"text", &mut out));
    assert_eq!(out.as_str(), "say __go___n");
    assert!(!json::string_member(br#"{"text":5}"#, b"text", &mut out));
    assert!(!json::string_member(br#"{"other":"x"}"#, b"text", &mut out));
    assert!(out.is_empty(), "a miss leaves nothing behind");
}

#[test]
fn the_already_executed_list_is_read_and_bounded() {
    let mut out = FixedStr::<{ req::ALREADY_BYTES }>::new();
    req::already_executed(
        br#"{"text":"x","already_executed":["set_speed","set_incline"]}"#,
        &mut out,
    );
    assert_eq!(out.as_str(), "set_speed, set_incline");
    req::already_executed(br#"{"text":"x"}"#, &mut out);
    assert_eq!(out.as_str(), "");
    req::already_executed(br#"{"already_executed":"set_speed"}"#, &mut out);
    assert_eq!(out.as_str(), "", "not an array: nothing excluded");
    let many: Vec<String> = (0..200).map(|i| format!("\"tool_{i}\"")).collect();
    let body = format!(r#"{{"already_executed":[{}]}}"#, many.join(","));
    req::already_executed(body.as_bytes(), &mut out);
    assert!(out.len() <= req::ALREADY_BYTES);
}

// ---------------------------------------------------------------------------
// The coach's context (gap #42): HR, interval name, time remaining
// ---------------------------------------------------------------------------

#[test]
fn the_state_line_names_heart_rate_interval_and_time_remaining() {
    let mut out = FixedStr::<{ req::STATE_BYTES }>::new();
    state::render(
        &Snapshot {
            speed_tenths: 35,
            incline_half: 3,
            heart_rate: Some(142),
            program: state::Program::Running(Running {
                paused: false,
                interval: 1,
                intervals: 3,
                interval_name: "Climb",
                interval_remaining_s: 95,
                elapsed_s: 400,
                remaining_s: 635,
            }),
        },
        &mut out,
    );
    let s = out.as_str();
    assert!(s.contains("belt 3.5 mph"), "{s}");
    assert!(s.contains("incline 1.5%"), "{s}");
    assert!(s.contains("heart rate 142 bpm"), "{s}");
    assert!(s.contains("interval 2 of 3 (Climb)"), "{s}");
    assert!(s.contains("95s left in this interval"), "{s}");
    assert!(s.contains("635s left in the workout"), "{s}");
    assert!(s.contains("400s elapsed"), "{s}");
}

#[test]
fn no_heart_rate_is_said_plainly_and_the_line_never_saturates() {
    let mut out = FixedStr::<{ req::STATE_BYTES }>::new();
    state::render(
        &Snapshot {
            speed_tenths: 0,
            incline_half: 0,
            heart_rate: None,
            program: state::Program::None,
        },
        &mut out,
    );
    assert!(!out.as_str().contains("heart rate"));
    assert!(out.as_str().contains("No workout is loaded."));
    // Widest plausible: every number at full width, a full interval name.
    let name = "N".repeat(program_core::model::MAX_NAME);
    state::render(
        &Snapshot {
            speed_tenths: 120,
            incline_half: 30,
            heart_rate: Some(65535),
            program: state::Program::Running(Running {
                paused: true,
                interval: 999,
                intervals: 1000,
                interval_name: &name,
                interval_remaining_s: i64::from(u32::MAX),
                elapsed_s: i64::from(u32::MAX),
                remaining_s: i64::from(u32::MAX),
            }),
        },
        &mut out,
    );
    let s = out.as_str();
    assert!(
        s.len() < req::STATE_BYTES && s.ends_with("left in the workout."),
        "saturated: {s}"
    );
}

#[test]
fn a_negative_remaining_time_is_reported_as_zero() {
    let mut out = FixedStr::<{ req::STATE_BYTES }>::new();
    state::render(
        &Snapshot {
            speed_tenths: 10,
            incline_half: 0,
            heart_rate: None,
            program: state::Program::Running(Running {
                paused: false,
                interval: 0,
                intervals: 1,
                interval_name: "A",
                interval_remaining_s: -4,
                elapsed_s: 10,
                remaining_s: -4,
            }),
        },
        &mut out,
    );
    assert!(out.as_str().contains("0s left in this interval"), "{}", out.as_str());
}
