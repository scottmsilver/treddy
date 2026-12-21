//! Passive BLE endpoint discovery beacon (Scan Response Manufacturer Specific Data).
//!
//! Broadcast inside the BLE Scan Response of `"Treddy"` (keeping the
//! primary FTMS `0x1826` advertisement untouched) so the Android companion app
//! discovered the device's LAN HTTPS endpoint with zero pairing, zero GATT
//! connect, and zero mDNS multicast on the ESP32. HISTORICAL: the firmware has no
//! LAN endpoint any more (see `esp32tap::ble::ftms`), so it never fills this in;
//! the codec stays host-tested.
//!
//! Wire layout (14 bytes passed as NimBLE `mfg_data` for AD type `0xFF`;
//! total AD structure = 1 len + 1 type + 14 data = 16 bytes <= 31-byte scan
//! response):
//!
//! | Offset | Size | Field                                                    |
//! |--------|------|----------------------------------------------------------|
//! | 0..2   | 2 B  | Company ID `0xFFFF` little-endian (`[0xFF, 0xFF]`)       |
//! | 2..6   | 4 B  | ASCII magic `"TRDY"` (`[0x54, 0x52, 0x44, 0x59]`)        |
//! | 6      | 1 B  | Version `0x01`                                           |
//! | 7      | 1 B  | Flags (`bit 0 = 1` for `https://`, `0` for `http://`)    |
//! | 8..12  | 4 B  | IPv4 address (network/big-endian order)                  |
//! | 12..14 | 2 B  | TCP port (`u16` big-endian)                              |

/// Company Identifier `0xFFFF` (testing/internal use) in little-endian byte order.
pub const COMPANY_ID_LE: [u8; 2] = [0xFF, 0xFF];

/// Four-byte ASCII magic identifying a Treddy endpoint beacon.
pub const MAGIC: [u8; 4] = *b"TRDY";

/// Beacon format version.
pub const VERSION: u8 = 0x01;

/// Flags bit 0: `1` = `https://`, `0` = `http://`.
pub const FLAG_HTTPS: u8 = 0x01;

/// Total length of Manufacturer Specific Data (`mfg_data` field: 2 B company ID + 12 B payload).
pub const MFG_DATA_LEN: usize = 14;

/// Decoded endpoint advertisement.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub struct EndpointBeacon {
    pub ipv4: [u8; 4],
    pub port: u16,
    pub https: bool,
}

/// Reject `0.0.0.0/8`, loopback `127.0.0.0/8`, `255.255.255.255`, and
/// multicast/reserved `>= 224.0.0.0`.
#[inline]
pub const fn is_valid_unicast_ipv4(ipv4: [u8; 4]) -> bool {
    ipv4[0] != 0 && ipv4[0] != 127 && ipv4[0] < 224
}

/// Encode an IPv4 endpoint into the 14-byte Manufacturer Specific Data value
/// (`[0xFF, 0xFF, 'T', 'R', 'D', 'Y', 1, flags, a, b, c, d, port_hi, port_lo]`).
///
/// Returns `None` when the device has no valid unicast IPv4 (`0.0.0.0`,
/// broadcast, or multicast `>= 224`) or `port == 0`, so the caller omits the
/// `0xFF` AD entry from the scan response until a real DHCP lease is bound.
pub fn encode_endpoint_mfg_data(
    ipv4: [u8; 4],
    port: u16,
    https: bool,
) -> Option<[u8; MFG_DATA_LEN]> {
    if !is_valid_unicast_ipv4(ipv4) || port == 0 {
        return None;
    }
    let port_be = port.to_be_bytes();
    Some([
        COMPANY_ID_LE[0],
        COMPANY_ID_LE[1],
        MAGIC[0],
        MAGIC[1],
        MAGIC[2],
        MAGIC[3],
        VERSION,
        if https { FLAG_HTTPS } else { 0 },
        ipv4[0],
        ipv4[1],
        ipv4[2],
        ipv4[3],
        port_be[0],
        port_be[1],
    ])
}

/// Decode a 14+ byte Manufacturer Specific Data slice (including the leading
/// 2-byte LE Company ID) back into an [`EndpointBeacon`].
pub fn decode_endpoint_mfg_data(raw: &[u8]) -> Option<EndpointBeacon> {
    if raw.len() < MFG_DATA_LEN {
        return None;
    }
    if raw[0..2] != COMPANY_ID_LE || raw[2..6] != MAGIC || raw[6] != VERSION {
        return None;
    }
    let ipv4 = [raw[8], raw[9], raw[10], raw[11]];
    let port = u16::from_be_bytes([raw[12], raw[13]]);
    if !is_valid_unicast_ipv4(ipv4) || port == 0 {
        return None;
    }
    Some(EndpointBeacon {
        ipv4,
        port,
        https: (raw[7] & FLAG_HTTPS) != 0,
    })
}
