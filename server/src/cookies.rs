//! Short-lived signed cookies for the steps before a session exists.

use base64::{Engine, engine::general_purpose::URL_SAFE_NO_PAD};
use hmac::{Hmac, KeyInit, Mac};
use sha2::Sha256;

#[derive(Clone, Copy)]
pub enum Purpose {
    SignIn,
    Welcome,
}

pub fn sign(purpose: Purpose, payload: &[u8], expires_at: i64, secret: &[u8]) -> String {
    let body = format!("{expires_at}.{}", URL_SAFE_NO_PAD.encode(payload));
    let tag = mac(purpose, &body, secret).finalize().into_bytes();
    format!("{body}.{}", URL_SAFE_NO_PAD.encode(tag))
}

pub fn open(purpose: Purpose, value: &str, now: i64, secret: &[u8]) -> Option<Vec<u8>> {
    let (body, tag) = value.rsplit_once('.')?;
    let tag = URL_SAFE_NO_PAD.decode(tag).ok()?;
    mac(purpose, body, secret).verify_slice(&tag).ok()?;
    let (expires_at, payload) = body.split_once('.')?;
    if now >= expires_at.parse().ok()? {
        return None;
    }
    URL_SAFE_NO_PAD.decode(payload).ok()
}

/// The key is derived, so these cookies never share a key with the broker's tokens.
fn mac(purpose: Purpose, body: &str, secret: &[u8]) -> Hmac<Sha256> {
    let new = |key: &[u8]| Hmac::<Sha256>::new_from_slice(key).expect("HMAC takes any key length");
    let mut derive = new(secret);
    derive.update(b"treddy-sync cookie v1");
    let mut mac = new(&derive.finalize().into_bytes());
    mac.update(match purpose {
        Purpose::SignIn => b"sign-in.",
        Purpose::Welcome => b"welcome.",
    });
    mac.update(body.as_bytes());
    mac
}

#[cfg(test)]
mod tests {
    use super::*;

    const SECRET: &[u8] = b"0123456789abcdef0123456789abcdef";

    #[test]
    fn round_trips() {
        let value = sign(Purpose::SignIn, b"a|b.c", 100, SECRET);
        assert_eq!(open(Purpose::SignIn, &value, 99, SECRET).unwrap(), b"a|b.c");
    }

    #[test]
    fn a_changed_byte_is_refused() {
        let value = sign(Purpose::SignIn, b"payload", 100, SECRET);
        for i in 0..value.len() {
            let mut bytes = value.clone().into_bytes();
            bytes[i] = if bytes[i] == b'A' { b'B' } else { b'A' };
            let changed = String::from_utf8(bytes).unwrap();
            assert_eq!(open(Purpose::SignIn, &changed, 0, SECRET), None, "byte {i}");
        }
        assert_eq!(open(Purpose::SignIn, "", 0, SECRET), None);
        assert_eq!(open(Purpose::SignIn, &value, 0, b"another secret"), None);
    }

    #[test]
    fn expired_is_refused() {
        let value = sign(Purpose::SignIn, b"payload", 100, SECRET);
        assert_eq!(open(Purpose::SignIn, &value, 100, SECRET), None);
    }

    #[test]
    fn a_sign_in_cookie_cannot_be_used_as_a_welcome_cookie() {
        let value = sign(Purpose::SignIn, b"payload", 100, SECRET);
        assert_eq!(open(Purpose::Welcome, &value, 0, SECRET), None);
    }
}
