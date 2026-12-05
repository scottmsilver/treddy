use ble_core::beacon::{
    decode_endpoint_mfg_data, encode_endpoint_mfg_data, EndpointBeacon, COMPANY_ID_LE, FLAG_HTTPS,
    MAGIC, MFG_DATA_LEN, VERSION,
};

#[test]
fn encodes_board1_https_endpoint_byte_for_byte() {
    let encoded = encode_endpoint_mfg_data([192, 168, 1, 194], 8000, true)
        .expect("valid LAN IPv4 and port must encode");
    assert_eq!(encoded.len(), MFG_DATA_LEN);
    assert_eq!(
        encoded,
        [
            0xFF, 0xFF, // Company ID 0xFFFF (LE)
            0x54, 0x52, 0x44, 0x59, // "TRDY"
            0x01, // Version 1
            0x01, // Flags: bit 0 = HTTPS
            192, 168, 1, 194, // IPv4 big-endian
            0x1F, 0x40, // Port 8000 big-endian
        ]
    );
    assert_eq!(&encoded[0..2], &COMPANY_ID_LE);
    assert_eq!(&encoded[2..6], &MAGIC);
    assert_eq!(encoded[6], VERSION);
    assert_eq!(encoded[7], FLAG_HTTPS);
    // Total AD structure = 1 (len) + 1 (type 0xFF) + 14 (mfg data) = 16 B <= 31 B scan rsp.
    assert!(2 + encoded.len() <= 31);
}

#[test]
fn encodes_http_endpoint_and_round_trips_high_octets() {
    let encoded = encode_endpoint_mfg_data([172, 16, 254, 254], 8080, false)
        .expect("valid HTTP endpoint must encode");
    assert_eq!(encoded[7], 0x00);
    assert_eq!(&encoded[12..14], &8080u16.to_be_bytes());
    assert_eq!(
        decode_endpoint_mfg_data(&encoded),
        Some(EndpointBeacon {
            ipv4: [172, 16, 254, 254],
            port: 8080,
            https: false,
        })
    );
}

#[test]
fn rejects_unjoined_zero_broadcast_multicast_and_zero_port() {
    assert_eq!(encode_endpoint_mfg_data([0, 0, 0, 0], 8000, true), None);
    assert_eq!(encode_endpoint_mfg_data([0, 1, 2, 3], 8000, true), None);
    assert_eq!(encode_endpoint_mfg_data([127, 0, 0, 1], 8000, true), None);
    assert_eq!(encode_endpoint_mfg_data([255, 255, 255, 255], 8000, true), None);
    assert_eq!(encode_endpoint_mfg_data([224, 0, 0, 251], 8000, true), None);
    assert_eq!(encode_endpoint_mfg_data([239, 255, 255, 250], 8000, true), None);
    assert_eq!(encode_endpoint_mfg_data([240, 0, 0, 1], 8000, true), None);
    assert_eq!(encode_endpoint_mfg_data([192, 168, 1, 194], 0, true), None);
}

#[test]
fn decoder_rejects_malformed_payloads() {
    let valid = encode_endpoint_mfg_data([10, 0, 2, 15], 8000, true).unwrap();
    assert_eq!(
        decode_endpoint_mfg_data(&valid),
        Some(EndpointBeacon {
            ipv4: [10, 0, 2, 15],
            port: 8000,
            https: true,
        })
    );

    // Truncated
    assert_eq!(decode_endpoint_mfg_data(&valid[..13]), None);
    assert_eq!(decode_endpoint_mfg_data(&[]), None);

    // Wrong company ID
    let mut bad_co = valid;
    bad_co[0] = 0x4C;
    assert_eq!(decode_endpoint_mfg_data(&bad_co), None);

    // Wrong magic
    let mut bad_magic = valid;
    bad_magic[2] = b'X';
    assert_eq!(decode_endpoint_mfg_data(&bad_magic), None);

    // Wrong version
    let mut bad_ver = valid;
    bad_ver[6] = 2;
    assert_eq!(decode_endpoint_mfg_data(&bad_ver), None);

    // Zero IP
    let mut zero_ip = valid;
    zero_ip[8..12].copy_from_slice(&[0, 0, 0, 0]);
    assert_eq!(decode_endpoint_mfg_data(&zero_ip), None);

    // Multicast IP
    let mut mcast_ip = valid;
    mcast_ip[8..12].copy_from_slice(&[224, 0, 0, 251]);
    assert_eq!(decode_endpoint_mfg_data(&mcast_ip), None);

    // Zero port
    let mut zero_port = valid;
    zero_port[12..14].copy_from_slice(&[0, 0]);
    assert_eq!(decode_endpoint_mfg_data(&zero_port), None);
}
