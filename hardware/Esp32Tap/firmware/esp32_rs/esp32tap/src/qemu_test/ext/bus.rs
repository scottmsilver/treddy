//! Motor-tap observation verbs (WP-C).
//!
//! Motor bytes are injected exactly as the harness already does it (anything
//! written to UART0 RX that is not a `QT ` line is motor-tap data), so there
//! is no injection verb: these only READ what the observation path decoded,
//! which `/api/status` and the debug surface do not expose until WP-D lands.
//!
//!  * `QT bus_state`: `QTOK bus_state speed=<tenths|none> incline=<half|none>
//!    dropped=N rejected=N contended=N pending=N`
//!  * `QT bus_map`: `QTOK bus_map <the status motor object>`

use crate::qt;
use safety_core::FixedStr;

fn num_or_none(v: Option<i32>) -> FixedStr<12> {
    let mut s: FixedStr<12> = FixedStr::new();
    match v {
        Some(v) => s.push_i64(v as i64),
        None => s.push_str("none"),
    }
    s
}

pub fn dispatch(verb: &str, _args: &str) -> bool {
    match verb {
        "bus_state" => {
            let o = crate::bus::observed_parts();
            let (dropped, rejected, contended, pending) = crate::bus::counters();
            let speed = num_or_none(o.speed.map(|v| v.get()));
            let incline = num_or_none(o.incline.map(|v| v.get()));
            qt!(
                "QTOK bus_state speed={} incline={} dropped={} rejected={} contended={} pending={}",
                speed.as_str(),
                incline.as_str(),
                dropped,
                rejected,
                contended,
                pending
            );
            true
        }
        "bus_map" => {
            // `qt!` prints at most 256 bytes and `FixedStr` truncates silently:
            // refuse a map that would come back as invalid JSON.
            let mut m: FixedStr<1024> = FixedStr::new();
            let _ = crate::bus::write_motor_map(&mut m);
            if m.len() > 220 {
                qt!("QTERR bus_map_too_long len={}", m.len());
            } else {
                qt!("QTOK bus_map {}", m.as_str());
            }
            true
        }
        _ => false,
    }
}
