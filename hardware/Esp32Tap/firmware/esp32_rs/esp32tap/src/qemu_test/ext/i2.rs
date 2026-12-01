//! Field-resilience verbs (WP-I2): the supervisor and the mDNS re-announce.
//!
//! * `QT sup_wedge <coach|ble|httpd>`: the tier stops counting as alive, as
//!   if it had stopped stamping `tasks::supervisor::STALE` ago
//!   (`supervisor::wedge`). The supervisor's decision is then the real one.
//! * `QT got_ip`: post the `IP_EVENT_ETH_GOT_IP` the DHCP client posts on a new
//!   lease, carrying the netif's current address. QEMU's slirp DHCP never
//!   changes the lease, so this is the only way to reach the re-announce.
//! * `QT heap_leave <bytes>` / `QT heap_release`: hold heap as ballast until
//!   only <bytes> are free, so QEMU's ~130 KB can stand in for the ~30 KB
//!   board 1 has after BLE. `QT heap_block <bytes>` holds one contiguous
//!   block with it; `QT heap_watch start|stop` reports the lowest free heap
//!   in between (bead rjlb).

use crate::qt;
use esp_idf_sys as sys;

pub fn dispatch(verb: &str, args: &str) -> bool {
    match verb {
        "sup_wedge" => {
            match crate::tasks::supervisor::tier_named(args.trim()) {
                Some(t) => {
                    crate::tasks::supervisor::wedge(t);
                    qt!("QTOK sup_wedge tier={}", args.trim());
                }
                None => qt!("QTERR sup_wedge unknown_tier"),
            }
            true
        }
        #[cfg(feature = "net")]
        "got_ip" => {
            let rc = post_got_ip();
            if rc == sys::ESP_OK {
                qt!("QTOK got_ip rc=0");
            } else {
                qt!("QTERR got_ip rc={}", rc);
            }
            true
        }
        // `QT mdns_storm <count>`: inject <count> realistic ~1400 B foreign mDNS
        // storm responses (same shape as `tools/storm_replay.py`) through the
        // live `esp_netif_receive` -> lwIP -> `espressif__mdns` RX path and
        // measure the peak heap drop from pinned RX buffers (bd wxcs, 2ge4).
        #[cfg(feature = "net")]
        "mdns_storm" => {
            let count: usize = args.trim().parse().unwrap_or(24).clamp(1, 64);
            let (d0, a0) = mdns_filter_counts();
            let (sent, before, min_free) = inject_mdns_storm(count);
            let (d1, a1) = mdns_filter_counts();
            let drop = before.saturating_sub(min_free);
            qt!(
                "QTOK mdns_storm sent={} before={} min_free={} drop={} filtered={} passed={}",
                sent,
                before,
                min_free,
                drop,
                d1.saturating_sub(d0),
                a1.saturating_sub(a0)
            );
            true
        }
        // `QT mdns_query <treadmill|host|dnssd|foreign>`: inject one multicast
        // mDNS query through `esp_netif_receive` to prove the responder answers
        // our names and ignores unrelated ones (bd wxcs).
        #[cfg(feature = "net")]
        "mdns_query" => {
            let kind = args.trim();
            let (d0, a0) = mdns_filter_counts();
            match inject_mdns_query(kind) {
                Some(rc) if rc == sys::ESP_OK => {
                    let (d1, a1) = mdns_filter_counts();
                    qt!(
                        "QTOK mdns_query kind={} rc=0 filtered={} passed={}",
                        kind,
                        d1.saturating_sub(d0),
                        a1.saturating_sub(a0)
                    );
                }
                Some(rc) => qt!("QTERR mdns_query kind={} rc={}", kind, rc),
                None => qt!("QTERR mdns_query unknown_kind"),
            }
            true
        }
        // `QT heap_leave <bytes>`: take heap as ballast, 1 KB at a time (the
        // heap is fragmented; one large block would not fit), until no more
        // than <bytes> are free (it answers with what it reached, which the
        // caller checks). `QT heap_release` gives it all back.
        "heap_leave" => {
            let want: u32 = args.trim().parse().unwrap_or(u32::MAX);
            let mut held = crate::context::lock(&BALLAST);
            loop {
                // SAFETY: an argument-free IDF accessor returning an integer.
                let free = unsafe { sys::esp_get_free_heap_size() };
                if free <= want.saturating_add(1024) {
                    break;
                }
                let mut v: Vec<u8> = Vec::new();
                if v.try_reserve_exact(1024).is_err() || held.try_reserve(1).is_err() {
                    break;
                }
                v.resize(1024, 0xA5);
                held.push(v);
            }
            let dma = sys::MALLOC_CAP_DMA | sys::MALLOC_CAP_INTERNAL;
            // SAFETY: argument-free / integer-argument IDF accessors returning
            // integers by value. DMA-capable is reported apart: RTC fast RAM is
            // INTERNAL|8BIT heap but not DMA-capable, and a TLS record's AES
            // needs one DMA-capable block (dn53).
            #[rustfmt::skip]
            let (free, dma_free, dma_largest) = unsafe { (sys::esp_get_free_heap_size(), sys::heap_caps_get_free_size(dma), sys::heap_caps_get_largest_free_block(dma)) };
            qt!(
                "QTOK heap_leave held={} free={} dma_free={} dma_largest={}",
                held.len() * 1024,
                free,
                dma_free,
                dma_largest
            );
            true
        }
        // `QT heap_block <bytes>`: ONE contiguous block, held with the ballast
        // (bead rjlb). It stands in for what the coach's HTTPS call to Google
        // holds while a reply streams in (a 16 KB record buffer), which the
        // plain-HTTP stub a scenario points the coach at cannot make it hold.
        "heap_block" => {
            let want: usize = args.trim().parse().unwrap_or(0);
            let mut held = crate::context::lock(&BALLAST);
            let mut v: Vec<u8> = Vec::new();
            if want == 0 || v.try_reserve_exact(want).is_err() || held.try_reserve(1).is_err() {
                qt!("QTERR heap_block no_block={}", want);
            } else {
                v.resize(want, 0xA5);
                held.push(v);
                // SAFETY: an argument-free IDF accessor returning an integer.
                let free = unsafe { sys::esp_get_free_heap_size() };
                qt!("QTOK heap_block held={} free={}", want, free);
            }
            true
        }
        // `QT heap_watch start` / `QT heap_watch stop`: the lowest free heap
        // between the two, from IDF's local-minimum monitor, so a scenario
        // can state the margin a burst left rather than the free heap after it.
        "heap_watch" => {
            match args.trim() {
                "start" => {
                    // SAFETY: argument-free IDF calls returning integers.
                    let rc = unsafe { sys::heap_caps_monitor_local_minimum_free_size_start() };
                    qt!("QTOK heap_watch started rc={}", rc);
                }
                "stop" => {
                    // SAFETY: as above; the minimum is read before the monitor stops.
                    let (low, rc) = unsafe {
                        (
                            sys::esp_get_minimum_free_heap_size(),
                            sys::heap_caps_monitor_local_minimum_free_size_stop(),
                        )
                    };
                    qt!("QTOK heap_watch lowest={} rc={}", low, rc);
                }
                _ => qt!("QTERR heap_watch usage=start|stop"),
            }
            true
        }
        "heap_release" => {
            let mut held = crate::context::lock(&BALLAST);
            let n = held.len() * 1024;
            *held = Vec::new();
            qt!("QTOK heap_release freed={}", n);
            true
        }
        _ => false,
    }
}

/// `QT heap_leave`'s ballast. Test image only.
static BALLAST: std::sync::Mutex<Vec<Vec<u8>>> = std::sync::Mutex::new(Vec::new());

#[cfg(feature = "net")]
fn post_got_ip() -> sys::esp_err_t {
    let netif = crate::net::netif();
    if netif.is_null() {
        return sys::ESP_ERR_INVALID_STATE;
    }
    // SAFETY: `ev` is a bindgen POD (a pointer, three u32 addresses, a bool)
    // for which all-zero is valid; every field a handler reads is set. `netif`
    // is the live IDF-owned handle, `ip_info` is written by the callee on
    // ESP_OK, and `esp_event_post` COPIES `size_of` bytes of `ev` into its
    // queue before returning, so the stack value need not outlive the call.
    // `IP_EVENT` is an immutable base-name pointer read by value.
    unsafe {
        let mut ev: sys::ip_event_got_ip_t = core::mem::zeroed();
        ev.esp_netif = netif;
        let rc = sys::esp_netif_get_ip_info(netif, &mut ev.ip_info);
        if rc != sys::ESP_OK {
            return rc;
        }
        sys::esp_event_post(
            sys::IP_EVENT,
            sys::ip_event_t_IP_EVENT_ETH_GOT_IP as i32,
            &ev as *const sys::ip_event_got_ip_t as *const core::ffi::c_void,
            core::mem::size_of::<sys::ip_event_got_ip_t>(),
            crate::tasks::ms_to_ticks(1000),
        )
    }
}

#[cfg(feature = "net")]
fn ipv4_checksum(hdr: &[u8; 20]) -> u16 {
    let mut sum: u32 = 0;
    let mut i = 0;
    while i < 20 {
        sum += u16::from_be_bytes([hdr[i], hdr[i + 1]]) as u32;
        i += 2;
    }
    while (sum >> 16) != 0 {
        sum = (sum & 0xFFFF) + (sum >> 16);
    }
    !(sum as u16)
}

/// Wrap a DNS payload in an Ethernet + IPv4 + UDP multicast frame from
/// 10.0.2.2:5353 -> 224.0.0.251:5353 (same subnet as QEMU's 10.0.2.15/24)
/// and hand it to `esp_netif_receive`.
#[cfg(feature = "net")]
fn inject_mdns_frame(dns: &[u8]) -> sys::esp_err_t {
    let netif = crate::net::netif();
    if netif.is_null() {
        return sys::ESP_ERR_INVALID_STATE;
    }
    let udp_len = 8 + dns.len();
    let ip_len = 20 + udp_len;
    let frame_len = 14 + ip_len;
    let mut eth_ip_udp = [0u8; 42];
    // Ethernet: IPv4 multicast MAC for 224.0.0.251 + peer src MAC + IPv4 ethertype.
    eth_ip_udp[0..6].copy_from_slice(&[0x01, 0x00, 0x5e, 0x00, 0x00, 0xfb]);
    eth_ip_udp[6..12].copy_from_slice(&[0x02, 0x00, 0x00, 0x00, 0x00, 0x02]);
    eth_ip_udp[12..14].copy_from_slice(&0x0800u16.to_be_bytes());
    // IPv4 header: 10.0.2.2 -> 224.0.0.251, TTL 255, UDP (17).
    let mut ip = [0u8; 20];
    ip[0] = 0x45;
    ip[2..4].copy_from_slice(&(ip_len as u16).to_be_bytes());
    ip[8] = 255;
    ip[9] = 17;
    ip[12..16].copy_from_slice(&[10, 0, 2, 2]);
    ip[16..20].copy_from_slice(&[224, 0, 0, 251]);
    let csum = ipv4_checksum(&ip);
    ip[10..12].copy_from_slice(&csum.to_be_bytes());
    eth_ip_udp[14..34].copy_from_slice(&ip);
    // UDP header: 5353 -> 5353, checksum 0 (valid per RFC 768 for IPv4).
    eth_ip_udp[34..36].copy_from_slice(&5353u16.to_be_bytes());
    eth_ip_udp[36..38].copy_from_slice(&5353u16.to_be_bytes());
    eth_ip_udp[38..40].copy_from_slice(&(udp_len as u16).to_be_bytes());

    // SAFETY: `malloc` returns a C-heap buffer matching `eth_l2_free` (`free`);
    // we copy `42 + dns.len() == frame_len` bytes into it before transferring
    // ownership to `esp_netif_receive`, which frees `buf` on every exit path
    // (`ethernetif_input`). `netif` was checked non-null above.
    unsafe {
        let buf = sys::malloc(frame_len as u32) as *mut u8;
        if buf.is_null() {
            return sys::ESP_ERR_NO_MEM;
        }
        core::ptr::copy_nonoverlapping(eth_ip_udp.as_ptr(), buf, 42);
        core::ptr::copy_nonoverlapping(dns.as_ptr(), buf.add(42), dns.len());
        sys::esp_netif_receive(netif, buf.cast(), frame_len, core::ptr::null_mut())
    }
}

/// Build a ~1,350-byte foreign mDNS storm response matching `storm_replay.py`:
/// QR=1, AA=1, AN=2 (`_googlecast._tcp.local` PTR + padded TXT).
#[cfg(feature = "net")]
fn build_storm_response(seq: u8) -> [u8; 1350] {
    let mut pkt = [0u8; 1350];
    // DNS header: flags=0x8400 (QR|AA), QD=0, AN=2, NS=0, AR=0.
    pkt[2..4].copy_from_slice(&0x8400u16.to_be_bytes());
    pkt[6..8].copy_from_slice(&2u16.to_be_bytes());
    let mut p = 12;
    let svc = b"\x0b_googlecast\x04_tcp\x05local\x00";
    // Answer 1: PTR _googlecast._tcp.local -> storm-XX._googlecast._tcp.local
    pkt[p..p + svc.len()].copy_from_slice(svc);
    p += svc.len();
    let rdata_len: u16 = 9 + svc.len() as u16;
    pkt[p..p + 2].copy_from_slice(&12u16.to_be_bytes()); // PTR
    pkt[p + 2..p + 4].copy_from_slice(&1u16.to_be_bytes()); // IN
    pkt[p + 4..p + 8].copy_from_slice(&120u32.to_be_bytes()); // TTL
    pkt[p + 8..p + 10].copy_from_slice(&rdata_len.to_be_bytes());
    p += 10;
    let inst = [
        8,
        b's',
        b't',
        b'o',
        b'r',
        b'm',
        b'-',
        b'0' + (seq / 10) % 10,
        b'0' + seq % 10,
    ];
    pkt[p..p + 9].copy_from_slice(&inst);
    p += 9;
    pkt[p..p + svc.len()].copy_from_slice(svc);
    p += svc.len();
    // Answer 2: TXT storm-XX._googlecast._tcp.local with padded TXT chunks to fill 1350 B.
    pkt[p..p + 9].copy_from_slice(&inst);
    p += 9;
    pkt[p..p + svc.len()].copy_from_slice(svc);
    p += svc.len();
    let txt_len = (pkt.len() - p - 10) as u16;
    pkt[p..p + 2].copy_from_slice(&16u16.to_be_bytes()); // TXT
    pkt[p + 2..p + 4].copy_from_slice(&0x8001u16.to_be_bytes()); // IN + flush
    pkt[p + 4..p + 8].copy_from_slice(&4500u32.to_be_bytes());
    pkt[p + 8..p + 10].copy_from_slice(&txt_len.to_be_bytes());
    p += 10;
    while p < pkt.len() {
        let rem = pkt.len() - p;
        let chunk = (rem - 1).min(60);
        pkt[p] = chunk as u8;
        p += 1;
        for b in &mut pkt[p..p + chunk] {
            *b = b'k';
        }
        p += chunk;
    }
    pkt
}

#[cfg(feature = "net")]
fn inject_mdns_storm(count: usize) -> (usize, u32, u32) {
    // SAFETY: argument-free IDF heap accessor returning an integer.
    let before = unsafe { sys::esp_get_free_heap_size() };
    let mut min_free = before;
    let mut sent = 0;
    for i in 0..count {
        let pkt = build_storm_response(i as u8);
        if inject_mdns_frame(&pkt) == sys::ESP_OK {
            sent += 1;
        }
        // SAFETY: argument-free IDF heap accessor returning an integer.
        let free = unsafe { sys::esp_get_free_heap_size() };
        if free < min_free {
            min_free = free;
        }
    }
    (sent, before, min_free)
}

#[cfg(feature = "net")]
fn mdns_filter_counts() -> (u32, u32) {
    // SAFETY: argument-free atomic counter reads exported by components/mdns_filter.
    unsafe { (sys::mdns_filter::mdns_filter_dropped(), sys::mdns_filter::mdns_filter_accepted()) }
}

#[cfg(feature = "net")]
fn inject_mdns_query(kind: &str) -> Option<sys::esp_err_t> {
    let (qname, qtype): (&[u8], u16) = match kind {
        "treadmill" => (b"\x0a_treadmill\x04_tcp\x05local\x00", 12), // PTR
        "host" => (b"\x08esp32tap\x05local\x00", 1),                  // A
        "dnssd" => (b"\x09_services\x07_dns-sd\x04_udp\x05local\x00", 12), // PTR
        "foreign" => (b"\x08_airplay\x04_tcp\x05local\x00", 12),     // PTR
        _ => return None,
    };
    let mut pkt = [0u8; 64];
    pkt[4..6].copy_from_slice(&1u16.to_be_bytes()); // QD=1, QR=0
    let end = 12 + qname.len();
    pkt[12..end].copy_from_slice(qname);
    pkt[end..end + 2].copy_from_slice(&qtype.to_be_bytes());
    pkt[end + 2..end + 4].copy_from_slice(&1u16.to_be_bytes()); // QCLASS=IN
    Some(inject_mdns_frame(&pkt[..end + 4]))
}
