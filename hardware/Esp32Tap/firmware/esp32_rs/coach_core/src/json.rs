//! Finding a TOP-LEVEL member of a small request body.
//!
//! `tool::member` finds the first `"key":` anywhere, which is right for a
//! model's flat argument object and wrong for a client's request envelope:
//! `POST /api/tool` carries a free-text `context` and an `args` object, and a
//! `"name"` inside either of them is data, not the tool's name. So this walks
//! the envelope once, tracking strings and depth, and reports a member only at
//! depth 1 and only once its whole value has been seen.
//!
//! Total: one pass over the input, depth bounded by [`MAX_DEPTH`], no indexing
//! without a bounds check, no recursion. A body that ends early, nests too
//! deeply or is not an object yields `None`.

/// Deepest nesting walked. A request body deeper than this is not one any
/// client of this device sends.
pub const MAX_DEPTH: usize = 16;

/// The byte span `[start, end)` of the value of top-level member `key`.
///
/// For a string value the span includes its quotes; for an object or array,
/// its brackets. The value is complete when reported (its closing bracket or
/// quote was seen), which is what lets a caller treat "present" as "intact".
pub fn top_member(body: &[u8], key: &[u8]) -> Option<(usize, usize)> {
    match lookup(body, key) {
        Lookup::Found(s, e) => Some((s, e)),
        Lookup::Absent | Lookup::Malformed => None,
    }
}

/// What [`lookup`] found.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum Lookup {
    /// The member's complete value spans `[start, end)`.
    Found(usize, usize),
    /// The object closed without the member.
    Absent,
    /// The body is not an object, or ended or broke before the member was
    /// found complete. Distinct from `Absent` because "the client sent a
    /// damaged value" and "the client sent none" deserve different answers.
    Malformed,
}

/// [`top_member`], telling "absent" apart from "damaged".
pub fn lookup(body: &[u8], key: &[u8]) -> Lookup {
    let mut i = skip_ws(body, 0);
    if body.get(i) != Some(&b'{') {
        return Lookup::Malformed;
    }
    i += 1;
    loop {
        i = skip_ws(body, i);
        match body.get(i) {
            Some(b'}') => return Lookup::Absent,
            None => return Lookup::Malformed,
            Some(b',') => {
                i += 1;
                continue;
            }
            Some(b'"') => {}
            Some(_) => return Lookup::Malformed,
        }
        let Some(k_end) = string_end(body, i) else {
            return Lookup::Malformed;
        };
        let k = &body[i + 1..k_end - 1];
        i = skip_ws(body, k_end);
        if body.get(i) != Some(&b':') {
            return Lookup::Malformed;
        }
        i = skip_ws(body, i + 1);
        let Some(v_end) = value_end(body, i) else {
            return Lookup::Malformed;
        };
        if k == key {
            return Lookup::Found(i, v_end);
        }
        i = v_end;
    }
}

/// Whether `body` is exactly one complete object, optionally surrounded by
/// whitespace. A request that is cut off, or carries trailing bytes, is not a
/// smaller request; for one that can move the belt, it is refused.
pub fn is_complete_object(body: &[u8]) -> bool {
    let i = skip_ws(body, 0);
    if body.get(i) != Some(&b'{') {
        return false;
    }
    match value_end(body, i) {
        Some(end) => skip_ws(body, end) == body.len(),
        None => false,
    }
}

/// The contents of a string value span (quotes stripped, escapes left as
/// sent), or `None` if the span is not a string.
pub fn str_contents(body: &[u8], span: (usize, usize)) -> Option<&[u8]> {
    let v = body.get(span.0..span.1)?;
    if v.len() >= 2 && v[0] == b'"' && v[v.len() - 1] == b'"' {
        Some(&v[1..v.len() - 1])
    } else {
        None
    }
}

/// Copy the top-level string member `key` into `out`, SANITISED
/// (`tool::sanitise`, so escapes arrive as `_`) and CUT at `out`'s capacity.
/// For free text — a narration, a workout description — where a longer value
/// is a longer sentence, not a different request. Returns false (and leaves
/// `out` empty) when the member is absent, damaged, or not a string.
pub fn string_member<const N: usize>(
    body: &[u8],
    key: &[u8],
    out: &mut safety_core::FixedStr<N>,
) -> bool {
    out.clear();
    let Some(span) = top_member(body, key) else {
        return false;
    };
    let Some(v) = str_contents(body, span) else {
        return false;
    };
    for &b in v.iter().take(N) {
        out.push_byte(crate::tool::sanitise(b));
    }
    true
}

fn skip_ws(b: &[u8], mut i: usize) -> usize {
    while i < b.len() && matches!(b[i], b' ' | b'\t' | b'\r' | b'\n') {
        i += 1;
    }
    i
}

/// One past the closing quote of the string starting at `i`.
fn string_end(b: &[u8], i: usize) -> Option<usize> {
    if b.get(i) != Some(&b'"') {
        return None;
    }
    let mut j = i + 1;
    while j < b.len() {
        match b[j] {
            b'"' => return Some(j + 1),
            b'\\' => j += 2,
            _ => j += 1,
        }
    }
    None
}

/// One past the end of the value starting at `i`.
fn value_end(b: &[u8], i: usize) -> Option<usize> {
    match b.get(i)? {
        b'"' => string_end(b, i),
        b'{' | b'[' => {
            // The open brackets, so a close must MATCH its opener: `{...]`
            // balances by count and is still not an object.
            let mut open = [0u8; MAX_DEPTH];
            let mut depth = 0usize;
            let mut j = i;
            while j < b.len() {
                match b[j] {
                    b'"' => {
                        j = string_end(b, j)?;
                        continue;
                    }
                    c @ (b'{' | b'[') => {
                        if depth >= MAX_DEPTH {
                            return None;
                        }
                        open[depth] = c;
                        depth += 1;
                    }
                    c @ (b'}' | b']') => {
                        depth = depth.checked_sub(1)?;
                        let want = if c == b'}' { b'{' } else { b'[' };
                        if open[depth] != want {
                            return None;
                        }
                        if depth == 0 {
                            return Some(j + 1);
                        }
                    }
                    _ => {}
                }
                j += 1;
            }
            None
        }
        _ => {
            // A scalar: runs to the next delimiter. It must be followed by
            // one, or the body ended inside it.
            let mut j = i;
            while j < b.len() && !matches!(b[j], b',' | b'}' | b']' | b' ' | b'\t' | b'\r' | b'\n') {
                j += 1;
            }
            if j == i || j >= b.len() {
                None
            } else {
                Some(j)
            }
        }
    }
}
