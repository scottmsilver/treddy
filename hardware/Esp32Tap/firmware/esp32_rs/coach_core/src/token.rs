//! The ephemeral Gemini Live token `GET /api/config` hands the voice client.
//!
//! The Pi mints one per `/api/config` with `auth_tokens.create` (v1alpha) and
//! returns `token.name` as `gemini_api_key`, so the per-device API key never
//! leaves the server. This device does the same, on the coach task (a mint is
//! a network round trip, and the httpd worker waits for nothing), and this file
//! is the part of it that can be tested on a host: where the request goes,
//! what it says, and what of the answer is believed.
//!
//! # No clock, so the server's defaults
//!
//! The Pi sets `expire_time` and `new_session_expire_time` from its wall
//! clock. This device has none, so the request names neither and the service
//! applies its defaults (30 minutes to expire, a new session must start within
//! about a minute of the mint). The firmware therefore treats a cached token
//! as fresh only for [`FRESH_SECS`] — counted on the monotonic clock from the
//! START of the mint round trip (the service minted it no earlier), so it is
//! conservative however slow the reply was.

use safety_core::FixedStr;

/// Longest token believed. A real one is `auth_tokens/` plus well under 200
/// characters; anything longer is refused rather than cut.
pub const TOKEN_BYTES: usize = 256;

/// What every token is named under.
pub const TOKEN_PREFIX: &str = "auth_tokens/";

/// The path, on the chat endpoint's own origin, that mints one.
pub const TOKEN_PATH: &str = "/v1alpha/auth_tokens";

/// The request body. `uses` is the Pi's 5; no times (see the module header).
/// A constant, so it needs no builder and cannot overflow.
pub const TOKEN_REQUEST: &str = r#"{"uses":5}"#;

/// How long a minted token is handed out, in seconds. Under the service's
/// default one-minute window for starting a session with it.
pub const FRESH_SECS: u64 = 45;

/// Whether `b` may appear in a token. The token is written verbatim into a
/// JSON string, so the set is the one a token actually uses and nothing that
/// could end or escape a string.
const fn token_byte(b: u8) -> bool {
    b.is_ascii_alphanumeric() || matches!(b, b'/' | b'_' | b'-' | b'.')
}

/// Read `{"name":"auth_tokens/..."}` into `out`. VALIDATED, not repaired: a
/// name that is not plainly a token (wrong prefix, empty tail, a byte outside
/// [`token_byte`], too long, or not a top-level string) leaves `out` empty and
/// returns false.
pub fn parse_token(body: &[u8], out: &mut FixedStr<TOKEN_BYTES>) -> bool {
    out.clear();
    let Some(span) = crate::json::top_member(body, b"name") else {
        return false;
    };
    let Some(v) = crate::json::str_contents(body, span) else {
        return false;
    };
    if v.len() <= TOKEN_PREFIX.len()
        || v.len() >= TOKEN_BYTES
        || !v.starts_with(TOKEN_PREFIX.as_bytes())
        || !v.iter().all(|&b| token_byte(b))
    {
        return false;
    }
    for &b in v {
        out.push_byte(b);
    }
    true
}

/// The mint endpoint for chat endpoint `chat_url`: its scheme and authority
/// plus [`TOKEN_PATH`].
///
/// DERIVED rather than configured, so there is still exactly ONE configurable
/// endpoint (`POST /api/coach/url`) and the key-pinning rule covers this
/// request the same way: the default chat URL yields the pinned host, and a
/// stub chat URL yields the stub (to which no key is ever sent).
pub fn endpoint_for<const N: usize>(chat_url: &str, out: &mut FixedStr<N>) -> bool {
    out.clear();
    let rest = if let Some(r) = chat_url.strip_prefix("https://") {
        r
    } else if let Some(r) = chat_url.strip_prefix("http://") {
        r
    } else {
        return false;
    };
    let authority = rest.split('/').next().unwrap_or("");
    if authority.is_empty() {
        return false;
    }
    let scheme_len = chat_url.len() - rest.len();
    if scheme_len + authority.len() + TOKEN_PATH.len() >= N {
        return false;
    }
    out.push_str(&chat_url[..scheme_len]);
    out.push_str(authority);
    out.push_str(TOKEN_PATH);
    true
}
