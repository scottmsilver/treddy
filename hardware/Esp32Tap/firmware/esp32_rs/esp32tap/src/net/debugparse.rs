//! The two tiny parsers `net::debug` needs, kept pure so they carry their own
//! tests and compile on the host with a bare `rustc --test` (the firmware
//! crate itself cannot). No allocation, no FFI, total on every input.

#![forbid(unsafe_code)]
#![allow(dead_code)]

/// Most lines `GET /api/log?lines=N` will honour. The ring holds far fewer
/// than this; the cap only keeps the number small and the parse total.
pub const MAX_LINES_QUERY: usize = 9_999;

/// JSON insignificant whitespace.
fn is_ws(b: u8) -> bool {
    matches!(b, b' ' | b'\t' | b'\r' | b'\n')
}

/// Index of the first byte of the VALUE of member `"<key>"`, or `None`.
///
/// ANCHORED AS A JSON MEMBER, like `net::api::parse_key_str`: the key must be
/// quoted and followed (past any JSON whitespace) by a colon, so
/// `{"note":"enabled","enabled":true}` reads the second occurrence rather than
/// misreading the first. The FIRST member that matches wins; this is a
/// scanner for small flat bodies, not a JSON parser, and a key repeated inside
/// a nested object is not distinguished.
fn member_value(body: &[u8], key: &[u8]) -> Option<usize> {
    if key.is_empty() || key.len() > 22 {
        return None;
    }
    let mut pat = [0u8; 24];
    pat[0] = b'"';
    pat[1..1 + key.len()].copy_from_slice(key);
    pat[1 + key.len()] = b'"';
    let pat = &pat[..key.len() + 2];
    let mut from = 0usize;
    while from + pat.len() <= body.len() {
        let rel = body[from..].windows(pat.len()).position(|w| w == pat)?;
        let mut i = from + rel + pat.len();
        from += rel + 1;
        while body.get(i).copied().is_some_and(is_ws) {
            i += 1;
        }
        if body.get(i) != Some(&b':') {
            continue; // the key text sat inside a value
        }
        i += 1;
        while body.get(i).copied().is_some_and(is_ws) {
            i += 1;
        }
        return Some(i);
    }
    None
}

/// The boolean after `"<key>"` in a small JSON object body.
///
/// Accepts `true`/`false`, the quoted forms, and `1`/`0` (what the Pi's
/// pydantic model accepts from a loose client). Anything else, including a
/// missing key, is `None`: a toggle that guessed would move a relay.
pub fn parse_key_bool(body: &[u8], key: &[u8]) -> Option<bool> {
    literal(body.get(member_value(body, key)?..)?)
}

/// The string after `"<key>"`, UNESCAPED into `out`; returns its length.
///
/// Text, not data: `\"` and `\\` become the character, `\/` becomes `/`, and
/// every other escape (`\n`, `\t`, `é`, ...) becomes ONE substitute byte
/// (a space for the whitespace escapes, `?` otherwise), so a message can
/// neither forge a line boundary nor lose everything after its first quote.
/// BOUNDED: a string longer than `out` keeps what fits (the caller wants a log
/// line, not a rejection). `None` if the member is absent, is not a string, or
/// the string is unterminated.
pub fn parse_key_string(body: &[u8], key: &[u8], out: &mut [u8]) -> Option<usize> {
    let mut i = member_value(body, key)?;
    if body.get(i) != Some(&b'"') {
        return None;
    }
    i += 1;
    let mut n = 0usize;
    loop {
        let b = *body.get(i)?;
        i += 1;
        let ch = match b {
            b'"' => return Some(n),
            b'\\' => {
                let e = *body.get(i)?;
                i += 1;
                match e {
                    b'"' | b'\\' | b'/' => e,
                    b'n' | b'r' | b't' => b' ',
                    b'u' => {
                        // \uXXXX: four hex digits, one substitute byte.
                        i = i.checked_add(4)?;
                        if i > body.len() {
                            return None;
                        }
                        b'?'
                    }
                    _ => b'?',
                }
            }
            other => other,
        };
        // When `out` is full, keep scanning to the closing quote (so an
        // unterminated string is still `None`) but store nothing more.
        if let Some(slot) = out.get_mut(n) {
            *slot = ch;
            n += 1;
        }
    }
}

fn literal(rest: &[u8]) -> Option<bool> {
    // A quoted form is the same word between quotes.
    let (word, quoted) = match rest.first() {
        Some(b'"') => (rest.get(1..)?, true),
        _ => (rest, false),
    };
    let take = |w: &[u8]| word.starts_with(w);
    let (value, len) = if take(b"true") {
        (true, 4)
    } else if take(b"false") {
        (false, 5)
    } else if take(b"1") {
        (true, 1)
    } else if take(b"0") {
        (false, 1)
    } else {
        return None;
    };
    let after = word.get(len..).unwrap_or(&[]);
    if quoted {
        return (after.first() == Some(&b'"')).then_some(value);
    }
    // The literal must END here: `trueish`, `10` and `1.5` are not booleans.
    match after.first() {
        None | Some(b',') | Some(b'}') | Some(b' ') | Some(b'\r') | Some(b'\n') | Some(b'\t') => {
            Some(value)
        }
        _ => None,
    }
}

/// `N` from a request URI's `?lines=N` (other parameters are ignored).
/// `None` when absent or not a plain number, so the caller applies its default.
pub fn parse_lines_query(uri: &[u8]) -> Option<usize> {
    let q = uri.iter().position(|&b| b == b'?')?;
    for pair in uri[q + 1..].split(|&b| b == b'&') {
        let Some(eq) = pair.iter().position(|&b| b == b'=') else {
            continue;
        };
        let (k, v) = (&pair[..eq], &pair[eq + 1..]);
        if k != b"lines" {
            continue;
        }
        if v.is_empty() || v.len() > 4 || !v.iter().all(u8::is_ascii_digit) {
            return None;
        }
        let mut n = 0usize;
        for d in v {
            n = n * 10 + usize::from(d - b'0');
        }
        return Some(n.min(MAX_LINES_QUERY));
    }
    None
}

/// Optional explicit action on `POST /api/program/pause?action=pause|resume`.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum PauseAction {
    Toggle,
    Pause,
    Resume,
}

/// Parse optional `action=pause` or `action=resume` from a request URI query.
///
/// - Absent `action` key -> `Some(PauseAction::Toggle)` (legacy toggle).
/// - `action=pause` -> `Some(PauseAction::Pause)` (idempotent pause, never resumes).
/// - `action=resume` -> `Some(PauseAction::Resume)` (idempotent resume, never pauses).
/// - `action=<anything else>` -> `None` (caller answers 400 rather than guessing).
pub fn parse_pause_action_query(uri: &[u8]) -> Option<PauseAction> {
    let Some(q) = uri.iter().position(|&b| b == b'?') else {
        return Some(PauseAction::Toggle);
    };
    for pair in uri[q + 1..].split(|&b| b == b'&') {
        let Some(eq) = pair.iter().position(|&b| b == b'=') else {
            if pair == b"action" {
                return None;
            }
            continue;
        };
        let (k, v) = (&pair[..eq], &pair[eq + 1..]);
        if k != b"action" {
            continue;
        }
        return match v {
            b"pause" => Some(PauseAction::Pause),
            b"resume" => Some(PauseAction::Resume),
            _ => None,
        };
    }
    Some(PauseAction::Toggle)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn bool_literals() {
        assert_eq!(parse_key_bool(br#"{"enabled":true}"#, b"enabled"), Some(true));
        assert_eq!(parse_key_bool(br#"{"enabled": false }"#, b"enabled"), Some(false));
        assert_eq!(parse_key_bool(br#"{"enabled":1}"#, b"enabled"), Some(true));
        assert_eq!(parse_key_bool(br#"{"enabled":0}"#, b"enabled"), Some(false));
        assert_eq!(parse_key_bool(br#"{"enabled":"true"}"#, b"enabled"), Some(true));
        assert_eq!(parse_key_bool(br#"{"enabled":"false"}"#, b"enabled"), Some(false));
        assert_eq!(parse_key_bool(br#"{"a":1,"enabled":true,"b":2}"#, b"enabled"), Some(true));
    }

    #[test]
    fn not_a_boolean_is_none() {
        for body in [
            &br#"{}"#[..],
            br#"{"enabled":"maybe"}"#,
            br#"{"enabled":7}"#,
            br#"{"enabled":10}"#,
            br#"{"enabled":1.5}"#,
            br#"{"enabled":trueish}"#,
            br#"{"enabled":null}"#,
            br#"{"enabled":"true}"#,
            br#"{"enabled"}"#,
            br#"{"enabled":"#,
            b"",
        ] {
            assert_eq!(parse_key_bool(body, b"enabled"), None, "{}", String::from_utf8_lossy(body));
        }
    }

    #[test]
    fn the_key_must_be_a_member_not_text_inside_a_value() {
        assert_eq!(parse_key_bool(br#"{"note":"enabled","enabled":true}"#, b"enabled"), Some(true));
        assert_eq!(parse_key_bool(br#"{"note":"enabled"}"#, b"enabled"), None);
        assert_eq!(parse_key_bool(br#"{"x_enabled":true}"#, b"enabled"), None);
    }

    #[test]
    fn any_json_whitespace_may_surround_the_colon() {
        // A pretty-printing client (or a proxy) sends these; a Stop that 400s
        // on a newline leaves the belt running.
        assert_eq!(parse_key_bool(b"{\"enabled\":\n true}", b"enabled"), Some(true));
        assert_eq!(parse_key_bool(b"{\"enabled\"\t:\r\n\tfalse}", b"enabled"), Some(false));
        assert_eq!(parse_key_bool(b"{ \"enabled\" : true }", b"enabled"), Some(true));
    }

    #[test]
    fn string_member_is_unescaped_and_bounded() {
        let mut out = [0u8; 16];
        let n = parse_key_string(br#"{"message":"say \"hi\" \\ ok"}"#, b"message", &mut out).unwrap();
        assert_eq!(&out[..n], br#"say "hi" \ ok"#);
        let n = parse_key_string(br#"{"message":"a\nb\tc\u00e9d\/e"}"#, b"message", &mut out).unwrap();
        assert_eq!(&out[..n], b"a b c?d/e");
        // Longer than the buffer: what fits is kept, not an error.
        let n = parse_key_string(br#"{"message":"0123456789abcdefXYZ"}"#, b"message", &mut out).unwrap();
        assert_eq!(&out[..n], b"0123456789abcdef");
        // Absent, not a string, unterminated.
        assert_eq!(parse_key_string(br#"{"x":1}"#, b"message", &mut out), None);
        assert_eq!(parse_key_string(br#"{"message":5}"#, b"message", &mut out), None);
        assert_eq!(parse_key_string(br#"{"message":"abc"#, b"message", &mut out), None);
        // The key as text inside a value is not the member.
        let n = parse_key_string(br#"{"note":"message","message":"real"}"#, b"message", &mut out).unwrap();
        assert_eq!(&out[..n], b"real");
    }

    #[test]
    fn lines_query() {
        assert_eq!(parse_lines_query(b"/api/log"), None);
        assert_eq!(parse_lines_query(b"/api/log?lines=3"), Some(3));
        assert_eq!(parse_lines_query(b"/api/log?lines=0"), Some(0));
        assert_eq!(parse_lines_query(b"/api/log?x=1&lines=25&y=2"), Some(25));
        assert_eq!(parse_lines_query(b"/api/log?lines=99999"), None);
        assert_eq!(parse_lines_query(b"/api/log?lines=-1"), None);
        assert_eq!(parse_lines_query(b"/api/log?lines="), None);
        assert_eq!(parse_lines_query(b"/api/log?lines=abc"), None);
        assert_eq!(parse_lines_query(b"/api/log?lines"), None);
        assert_eq!(parse_lines_query(b"/api/log?x&lines=4"), Some(4));
    }

    #[test]
    fn pause_action_query() {
        assert_eq!(parse_pause_action_query(b"/api/program/pause"), Some(PauseAction::Toggle));
        assert_eq!(parse_pause_action_query(b"/api/program/pause?foo=1"), Some(PauseAction::Toggle));
        assert_eq!(parse_pause_action_query(b"/api/program/pause?fraction=pause"), Some(PauseAction::Toggle));
        assert_eq!(parse_pause_action_query(b"/api/program/pause?action=pause"), Some(PauseAction::Pause));
        assert_eq!(parse_pause_action_query(b"/api/program/pause?x=1&action=resume&y=2"), Some(PauseAction::Resume));
        assert_eq!(parse_pause_action_query(b"/api/program/pause?action=bogus"), None);
        assert_eq!(parse_pause_action_query(b"/api/program/pause?action="), None);
        assert_eq!(parse_pause_action_query(b"/api/program/pause?action"), None);
    }
}
