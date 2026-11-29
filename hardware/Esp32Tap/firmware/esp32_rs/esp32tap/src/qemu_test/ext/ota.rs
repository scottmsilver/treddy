//! Update-tier verbs (WP-I1). Test image only.
//!
//! `QT ota_token <64 hex>` provisions the update token the way the USB tool
//! does (same partition, namespace and key; see `net::ota`). The argument is
//! never echoed back. `QT ota_noconfirm` makes the next boot skip
//! `net::ota::confirm_boot`, which is how the scenario shows the bootloader
//! rolling back an image that never confirmed, without building a second,
//! broken firmware.

use crate::qt;

pub fn dispatch(verb: &str, args: &str) -> bool {
    match verb {
        "ota_token" => {
            if crate::net::ota::qt_set_token(args.trim()) {
                qt!("QTOK ota_token ok=1");
            } else {
                qt!("QTERR ota_token");
            }
            true
        }
        "ota_noconfirm" => {
            if crate::net::ota::qt_set_noconfirm() {
                qt!("QTOK ota_noconfirm next_boot=unconfirmed");
            } else {
                qt!("QTERR ota_noconfirm");
            }
            true
        }
        _ => false,
    }
}
