//! The two tiny parsers `net::debug` needs, kept pure so they carry their own
//! tests and compile on the host with a bare `rustc --test` (the firmware
//! crate itself cannot). No allocation, no FFI, total on every input.

#![forbid(unsafe_code)]
#![allow(dead_code)]

/// Most lines `GET /api/log?lines=N` will honour. The ring holds far fewer
/// than this; the cap only keeps the number small and the parse total.
pub const MAX_LINES_QUERY: usize = 9_999;

/// The boolean after `"<key>"` in a small JSON object body.
///
/// ANCHORED AS A JSON MEMBER, like `net::api::parse_key_str`: the key must be
/// quoted and followed by a colon, so `{"note":"enabled","enabled":true}`
/// reads the second occurrence rather than misreading the first. Accepts
/// `true`/`false`, the quoted forms, and `1`/`0` (what the Pi's pydantic model
/// accepts from a loose client). Anything else, including a missing key, is
/// `None`: a toggle that guessed would move a relay.
pub fn parse_key_bool(body: &[u8], key: &[u8]) -> Option<bool> {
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
        while body.get(i) == Some(&b' ') {
            i += 1;
        }
        if body.get(i) != Some(&b':') {
            continue; // the key text sat inside a value
        }
        i += 1;
        while body.get(i) == Some(&b' ') {
            i += 1;
        }
        let rest = body.get(i..)?;
        return literal(rest);
    }
    None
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
}
