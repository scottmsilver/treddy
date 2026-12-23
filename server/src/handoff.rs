//! Checks the identity broker's one-minute sign-in token.
//! Contract: `silver-oauth/docs/identity-only.md`.

use base64::{Engine, engine::general_purpose::URL_SAFE_NO_PAD};
use hmac::{Hmac, KeyInit, Mac};
use serde::Deserialize;
use sha2::Sha256;

use crate::accounts::normalize_email;

const MAX_TOKEN_BYTES: usize = 4096;
const MAX_LIFETIME_S: i64 = 60;
const IAT_LEEWAY_S: i64 = 5;

pub struct HandoffConfig {
    pub issuer: String,
    pub audience: String,
    pub secret: String,
}

#[derive(Clone, Debug, PartialEq)]
pub struct Identity {
    pub sub: String,
    pub email: String,
    pub jti: String,
    pub exp: i64,
}

/// The reason is safe to log: it never holds anything from the token.
#[derive(Debug, PartialEq)]
pub struct HandoffError(pub &'static str);

pub fn verify(
    token: &str,
    cfg: &HandoffConfig,
    nonce: &str,
    now: i64,
) -> Result<Identity, HandoffError> {
    if token.len() > MAX_TOKEN_BYTES {
        return Err(HandoffError("too long"));
    }
    let mut parts = token.split('.');
    let (Some(header), Some(payload), Some(signature), None) =
        (parts.next(), parts.next(), parts.next(), parts.next())
    else {
        return Err(HandoffError("not a token"));
    };
    let decode = |part: &str| {
        URL_SAFE_NO_PAD
            .decode(part)
            .map_err(|_| HandoffError("not base64url"))
    };

    // Nothing in the token is read until its signature holds, and the algorithm is ours to choose.
    let mut mac = Hmac::<Sha256>::new_from_slice(cfg.secret.as_bytes())
        .map_err(|_| HandoffError("bad secret"))?;
    mac.update(header.as_bytes());
    mac.update(b".");
    mac.update(payload.as_bytes());
    mac.verify_slice(&decode(signature)?)
        .map_err(|_| HandoffError("bad signature"))?;

    let header: Header =
        serde_json::from_slice(&decode(header)?).map_err(|_| HandoffError("bad header"))?;
    if header.alg != "HS256" || header.crit.is_some() {
        return Err(HandoffError("wrong algorithm"));
    }
    let c: Claims =
        serde_json::from_slice(&decode(payload)?).map_err(|_| HandoffError("bad claims"))?;
    let lifetime = c.exp.checked_sub(c.iat).ok_or(HandoffError("bad times"))?;
    let checks = [
        (c.iss == cfg.issuer, "wrong issuer"),
        (c.aud == cfg.audience, "wrong audience"),
        (now < c.exp, "expired"),
        (c.iat <= now + IAT_LEEWAY_S, "issued in the future"),
        ((1..=MAX_LIFETIME_S).contains(&lifetime), "bad lifetime"),
        (c.email_verified, "email not verified"),
        (!nonce.is_empty() && c.nonce == nonce, "wrong nonce"),
        (!c.sub.is_empty(), "no subject"),
        (!c.jti.is_empty(), "no id"),
    ];
    for (ok, reason) in checks {
        if !ok {
            return Err(HandoffError(reason));
        }
    }
    Ok(Identity {
        email: normalize_email(&c.email).ok_or(HandoffError("bad email"))?,
        sub: c.sub,
        jti: c.jti,
        exp: c.exp,
    })
}

#[derive(Deserialize)]
struct Header {
    alg: String,
    /// Extensions a verifier must understand. We understand none.
    crit: Option<serde_json::Value>,
}

#[derive(Deserialize)]
struct Claims {
    iss: String,
    aud: String,
    sub: String,
    email: String,
    email_verified: bool,
    nonce: String,
    iat: i64,
    exp: i64,
    jti: String,
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::{Value, json};
    use sha2::Sha512;

    const NOW: i64 = 1_800_000_000;
    const SECRET: &str = "0123456789abcdef0123456789abcdef";

    fn cfg() -> HandoffConfig {
        HandoffConfig {
            issuer: "https://broker.example".into(),
            audience: "treddy-sync".into(),
            secret: SECRET.into(),
        }
    }

    fn claims() -> Value {
        json!({
            "iss": "https://broker.example", "aud": "treddy-sync", "sub": "g-1",
            "email": "Pat@Example.com", "email_verified": true, "nonce": "n-1",
            "iat": NOW, "exp": NOW + 60, "jti": "j-1"
        })
    }

    fn part(v: &Value) -> String {
        URL_SAFE_NO_PAD.encode(v.to_string())
    }

    fn token(claims: &Value, secret: &str) -> String {
        let body = format!(
            "{}.{}",
            part(&json!({"alg":"HS256","typ":"JWT"})),
            part(claims)
        );
        let mut mac = Hmac::<Sha256>::new_from_slice(secret.as_bytes()).unwrap();
        mac.update(body.as_bytes());
        format!(
            "{body}.{}",
            URL_SAFE_NO_PAD.encode(mac.finalize().into_bytes())
        )
    }

    fn with(key: &str, value: Value) -> String {
        let mut c = claims();
        c[key] = value;
        token(&c, SECRET)
    }

    fn without(key: &str) -> String {
        let mut c = claims();
        c.as_object_mut().unwrap().remove(key);
        token(&c, SECRET)
    }

    #[test]
    fn accepts_a_good_handoff_with_unknown_extra_claims() {
        let identity = verify(&with("hd", json!({"x": 1})), &cfg(), "n-1", NOW + 59).unwrap();
        assert_eq!(
            identity,
            Identity {
                sub: "g-1".into(),
                email: "pat@example.com".into(),
                jti: "j-1".into(),
                exp: NOW + 60
            }
        );
    }

    #[test]
    fn rejects_every_bad_handoff() {
        let good = token(&claims(), SECRET);
        let body = good.rsplit_once('.').unwrap().0;
        let none = format!("{}.{}.", part(&json!({"alg":"none"})), part(&claims()));
        // Signed correctly for its own algorithm, but not the one we accept.
        let hs512_body = format!("{}.{}", part(&json!({"alg":"HS512"})), part(&claims()));
        let mut mac = Hmac::<Sha512>::new_from_slice(SECRET.as_bytes()).unwrap();
        mac.update(hs512_body.as_bytes());
        let hs512 = format!(
            "{hs512_body}.{}",
            URL_SAFE_NO_PAD.encode(mac.finalize().into_bytes())
        );
        // An HS256 signature under a header that names something else.
        let relabelled_body = format!("{}.{}", part(&json!({"alg":"none"})), part(&claims()));
        let mut mac = Hmac::<Sha256>::new_from_slice(SECRET.as_bytes()).unwrap();
        mac.update(relabelled_body.as_bytes());
        let relabelled = format!(
            "{relabelled_body}.{}",
            URL_SAFE_NO_PAD.encode(mac.finalize().into_bytes())
        );

        let crit_body = format!(
            "{}.{}",
            part(&json!({"alg":"HS256","crit":["x"],"x":1})),
            part(&claims())
        );
        let mut mac = Hmac::<Sha256>::new_from_slice(SECRET.as_bytes()).unwrap();
        mac.update(crit_body.as_bytes());
        let crit = format!(
            "{crit_body}.{}",
            URL_SAFE_NO_PAD.encode(mac.finalize().into_bytes())
        );

        let rows: Vec<(&str, String)> = vec![
            (
                "wrong secret",
                token(&claims(), "another-secret-another-secret-00"),
            ),
            ("alg none", none),
            ("alg none, signed", relabelled),
            ("HS512", hs512),
            ("must-understand extension", crit),
            ("no signature", format!("{body}.")),
            ("cut signature", good[..good.len() - 4].into()),
            ("two parts", body.into()),
            ("four parts", format!("{good}.x")),
            ("empty", String::new()),
            ("wrong iss", with("iss", json!("https://evil.example"))),
            (
                "iss with a slash",
                with("iss", json!("https://broker.example/")),
            ),
            ("wrong aud", with("aud", json!("other-app"))),
            ("aud list", with("aud", json!(["treddy-sync"]))),
            ("61 s lifetime", with("exp", json!(NOW + 61))),
            ("exp before iat", with("iat", json!(NOW + 100))),
            ("huge negative iat", with("iat", json!(i64::MIN))),
            ("unverified email", with("email_verified", json!(false))),
            ("verified as text", with("email_verified", json!("true"))),
            ("verified missing", without("email_verified")),
            ("wrong nonce", with("nonce", json!("n-2"))),
            ("nonce missing", without("nonce")),
            ("empty sub", with("sub", json!(""))),
            ("bad email", with("email", json!("not an email"))),
            ("missing jti", without("jti")),
            ("empty jti", with("jti", json!(""))),
            ("over 4 KiB", with("pad", json!("x".repeat(5000)))),
        ];
        for (name, token) in rows {
            assert!(verify(&token, &cfg(), "n-1", NOW).is_err(), "{name}");
        }
        assert!(verify(&good, &cfg(), "n-1", NOW + 60).is_err(), "expired");
        assert!(
            verify(&good, &cfg(), "n-1", NOW - 6).is_err(),
            "from the future"
        );
        assert!(
            verify(&good, &cfg(), "n-1", NOW - 5).is_ok(),
            "small clock skew"
        );
        assert!(
            verify(&with("nonce", json!("")), &cfg(), "", NOW).is_err(),
            "empty nonce"
        );
    }
}
