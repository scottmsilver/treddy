//! `KeyCache` — last-seen console `hmph`/`inc` values, feeding the
//! console-takeover (auto-proxy) path.
//!
//! `exchange` returns `PrevValue`, which is owned and `Copy`. The console
//! takeover path is safety-critical, and a borrowed view of the previous value
//! could dangle once the cache is mutated; with an owned value there is no
//! borrow, no caller buffer and no lifetime contract to enforce.

use crate::kv::KV_FIELD_SIZE;

/// The previous value for a tracked key. Owned + `Copy` — it stays valid
/// across any subsequent mutation of the cache.
#[derive(Clone, Copy, PartialEq, Eq)]
pub struct PrevValue {
    bytes: [u8; KV_FIELD_SIZE],
    len: u8,
}

impl PrevValue {
    pub const fn empty() -> Self {
        PrevValue {
            bytes: [0u8; KV_FIELD_SIZE],
            len: 0,
        }
    }
    pub fn as_bytes(&self) -> &[u8] {
        &self.bytes[..self.len as usize]
    }
    pub fn as_str(&self) -> &str {
        core::str::from_utf8(self.as_bytes()).unwrap_or("")
    }
    pub fn len(&self) -> usize {
        self.len as usize
    }
    pub fn is_empty(&self) -> bool {
        self.len == 0
    }
}

impl core::fmt::Debug for PrevValue {
    fn fmt(&self, f: &mut core::fmt::Formatter<'_>) -> core::fmt::Result {
        core::fmt::Debug::fmt(self.as_str(), f)
    }
}
impl PartialEq<str> for PrevValue {
    fn eq(&self, other: &str) -> bool {
        self.as_bytes() == other.as_bytes()
    }
}
impl PartialEq<&str> for PrevValue {
    fn eq(&self, other: &&str) -> bool {
        self.as_bytes() == other.as_bytes()
    }
}

#[derive(Default)]
pub struct KeyCache {
    hmph: PrevValueSlot,
    inc: PrevValueSlot,
}

#[derive(Clone, Copy)]
struct PrevValueSlot {
    bytes: [u8; KV_FIELD_SIZE],
    len: u8,
}

impl Default for PrevValueSlot {
    fn default() -> Self {
        PrevValueSlot {
            bytes: [0u8; KV_FIELD_SIZE],
            len: 0,
        }
    }
}

impl KeyCache {
    pub const fn new() -> Self {
        KeyCache {
            hmph: PrevValueSlot {
                bytes: [0u8; KV_FIELD_SIZE],
                len: 0,
            },
            inc: PrevValueSlot {
                bytes: [0u8; KV_FIELD_SIZE],
                len: 0,
            },
        }
    }

    /// Return the previous value for `key` (empty if never seen) and store
    /// `value`, truncated to `KV_FIELD_SIZE - 1` bytes — the same cap as a
    /// `KvPair` field.
    ///
    /// Keys other than `hmph`/`inc` are not tracked: they leave the cache
    /// untouched and return empty.
    pub fn exchange(&mut self, key: &str, value: &str) -> PrevValue {
        let slot = match key {
            "hmph" => &mut self.hmph,
            "inc" => &mut self.inc,
            _ => return PrevValue::empty(),
        };

        let prev = PrevValue {
            bytes: slot.bytes,
            len: slot.len,
        };

        let src = value.as_bytes();
        let n = core::cmp::min(src.len(), KV_FIELD_SIZE - 1);
        slot.bytes = [0u8; KV_FIELD_SIZE];
        slot.bytes[..n].copy_from_slice(&src[..n]);
        slot.len = n as u8;

        prev
    }

    /// The last value stored for `key` (empty if never seen or untracked),
    /// WITHOUT storing anything. A read for observers (the field supervisor
    /// asks whether the console is commanding a moving belt); the takeover
    /// path keeps using [`KeyCache::exchange`].
    pub fn peek(&self, key: &str) -> PrevValue {
        let slot = match key {
            "hmph" => &self.hmph,
            "inc" => &self.inc,
            _ => return PrevValue::empty(),
        };
        PrevValue {
            bytes: slot.bytes,
            len: slot.len,
        }
    }
}

#[cfg(test)]
mod peek_tests {
    use super::*;

    // The supervisor's read of the console's last `hmph` must not disturb the
    // takeover baseline `exchange` keeps.
    #[test]
    fn peek_reads_the_last_value_without_changing_it() {
        let mut cache = KeyCache::new();
        assert!(cache.peek("hmph").is_empty());
        let _ = cache.exchange("hmph", "78");
        assert_eq!(cache.peek("hmph"), *"78");
        assert_eq!(cache.peek("hmph"), *"78");
        assert_eq!(cache.exchange("hmph", "A0"), *"78");
        assert!(cache.peek("belt").is_empty());
    }
}
