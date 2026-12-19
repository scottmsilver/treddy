package com.precor.treadmill.discovery

import com.precor.treadmill.ble.SmartGattPort

/**
 * Pure Kotlin parser and policy for Esp32Tap's passive BLE Scan Response beacon.
 *
 * Wire contract (shared byte-for-byte with `ble_core::beacon` in Esp32Tap firmware):
 * - Manufacturer Specific Data (AD type `0xFF`), Company ID `0xFFFF`
 * - Payload (12 bytes after 2-byte Company ID):
 *   - Bytes `0..3`: ASCII magic `"TRDY"` (`0x54, 0x52, 0x44, 0x59`)
 *   - Byte `4`: Version `0x01`
 *   - Byte `5`: Flags (`bit 0 = 1` -> `https://`, `0` -> `http://`)
 *   - Bytes `6..9`: IPv4 address (4 unsigned bytes big-endian)
 *   - Bytes `10..11`: TCP port (`u16` big-endian)
 */
const val BLE_COMPANY_ID = 0xFFFF
val BLE_MAGIC: ByteArray = byteArrayOf(0x54, 0x52, 0x44, 0x59) // "TRDY"
val BLE_MAGIC_MASK: ByteArray = byteArrayOf(-1, -1, -1, -1)
const val BLE_VERSION = 0x01
const val BLE_FLAG_HTTPS = 0x01
const val BLE_PAYLOAD_MIN_BYTES = 12
const val DEFAULT_BLE_DEVICE_NAME = "Treddy"

object BleTreadmillBeacon {

    /**
     * Parse the manufacturer-specific payload returned by
     * `ScanRecord.getManufacturerSpecificData(BLE_COMPANY_ID)`.
     * Returns `null` for malformed, wrong-version, non-unicast IPv4, or port-0 beacons.
     */
    fun parse(payload: ByteArray, deviceName: String? = null): DiscoveredTreadmill? {
        if (payload.size < BLE_PAYLOAD_MIN_BYTES) return null
        if (
            payload[0] != BLE_MAGIC[0] ||
            payload[1] != BLE_MAGIC[1] ||
            payload[2] != BLE_MAGIC[2] ||
            payload[3] != BLE_MAGIC[3]
        ) {
            return null
        }
        val version = payload[4].toInt() and 0xFF
        if (version != BLE_VERSION) return null

        val flags = payload[5].toInt() and 0xFF
        val https = (flags and BLE_FLAG_HTTPS) != 0

        val a = payload[6].toInt() and 0xFF
        val b = payload[7].toInt() and 0xFF
        val c = payload[8].toInt() and 0xFF
        val d = payload[9].toInt() and 0xFF
        // Security: accept only private LAN IPv4 ranges (RFC 1918 + RFC 3927 link-local).
        // Rejects 0.x, loopback 127.x, multicast/broadcast >= 224.x, and public internet IPs.
        if (!isPrivateLanIpv4(a, b, c, d)) return null

        val port = ((payload[10].toInt() and 0xFF) shl 8) or (payload[11].toInt() and 0xFF)
        if (port == 0) return null

        val scheme = if (https) "https" else "http"
        val cleanName = deviceName?.trim()?.takeIf { it.isNotEmpty() } ?: DEFAULT_BLE_DEVICE_NAME
        return DiscoveredTreadmill(
            name = cleanName,
            baseUrl = "$scheme://$a.$b.$c.$d:$port",
        )
    }
}

/** True iff `a.b.c.d` is a private LAN IPv4 address (RFC 1918 or RFC 3927 link-local). */
internal fun isPrivateLanIpv4(a: Int, b: Int, c: Int, d: Int): Boolean {
    if (a !in 0..255 || b !in 0..255 || c !in 0..255 || d !in 0..255) return false
    return when {
        a == 10 -> true                         // 10.0.0.0/8
        a == 172 && b in 16..31 -> true         // 172.16.0.0/12
        a == 192 && b == 168 -> true            // 192.168.0.0/16
        a == 169 && b == 254 -> true            // 169.254.0.0/16
        else -> false
    }
}

private val IPV4_HOST_REGEX = Regex("""^https?://(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})(?::\d+)?$""", RegexOption.IGNORE_CASE)

internal fun isPrivateLanUrl(url: String): Boolean {
    val m = IPV4_HOST_REGEX.matchEntire(normalizeBaseUrl(url)) ?: return false
    val a = m.groupValues[1].toIntOrNull() ?: return false
    val b = m.groupValues[2].toIntOrNull() ?: return false
    val c = m.groupValues[3].toIntOrNull() ?: return false
    val d = m.groupValues[4].toIntOrNull() ?: return false
    return isPrivateLanIpv4(a, b, c, d)
}

internal fun normalizeBaseUrl(url: String): String = url.trim().trimEnd('/')

/**
 * Merge and deduplicate BLE and mDNS discovered treadmills by normalized [DiscoveredTreadmill.baseUrl],
 * preserving order and preferring non-default advertised names when both transports see the same URL.
 */
fun mergeDiscoveredTreadmills(
    bleFound: List<DiscoveredTreadmill>,
    mdnsFound: List<DiscoveredTreadmill>,
): List<DiscoveredTreadmill> {
    val byUrl = LinkedHashMap<String, DiscoveredTreadmill>()
    for (item in bleFound + mdnsFound) {
        val normalizedUrl = normalizeBaseUrl(item.baseUrl)
        if (normalizedUrl.isEmpty()) continue
        val normalizedName = item.name.trim().ifEmpty { DEFAULT_BLE_DEVICE_NAME }
        val candidate = DiscoveredTreadmill(name = normalizedName, baseUrl = normalizedUrl)
        val existing = byUrl[normalizedUrl]
        if (existing == null) {
            byUrl[normalizedUrl] = candidate
        } else if (existing.name == DEFAULT_BLE_DEVICE_NAME && candidate.name != DEFAULT_BLE_DEVICE_NAME) {
            byUrl[normalizedUrl] = candidate
        }
    }
    return byUrl.values.toList()
}

/**
 * Select an unambiguous replacement URL when `/ws` is disconnected and a passive BLE scan
 * detects that the treadmill's DHCP IP changed.
 *
 * Returns `null` if:
 * - [currentServerUrl] is blank (handled by SetupScreen),
 * - zero or multiple distinct treadmill URLs are seen (never guess between two boards),
 * - the beacon matches the current URL (not a DHCP change), or
 * - the beacon attempts to downgrade an `https://` connection to cleartext `http://`.
 */
fun selectRecoveredServerUrl(
    currentServerUrl: String,
    discovered: List<DiscoveredTreadmill>,
): String? {
    val current = normalizeBaseUrl(currentServerUrl)
    if (current.isEmpty()) return null

    val unique = mergeDiscoveredTreadmills(discovered, emptyList())
    if (unique.size != 1) return null

    val candidate = unique.single().baseUrl
    if (!isPrivateLanUrl(candidate)) return null
    if (candidate.equals(current, ignoreCase = true)) return null

    if (current.startsWith("https://", ignoreCase = true) && !candidate.startsWith("https://", ignoreCase = true)) {
        return null
    }
    return candidate
}

/**
 * Whether the recovery scan has a link to recover: the Wi-Fi link to the board, used only in
 * Wi-Fi mode (or when the app has no BLE transport at all).
 */
internal fun dhcpRecoveryApplies(hasBleTransport: Boolean, transportMode: String): Boolean =
    !hasBleTransport || transportMode == SmartGattPort.MODE_WIFI_LEGACY

/**
 * Rate-limits passive BLE DHCP-recovery scans while disconnected so the app never spams BLE.
 */
internal class BleDhcpRecoveryGate(
    private val minScanIntervalMs: Long = 30_000L,
) {
    private var lastScanAttemptMs: Long? = null

    @Synchronized
    fun shouldScanNow(nowMs: Long, connected: Boolean, savedUrl: String): Boolean {
        if (connected || savedUrl.isBlank()) return false
        val last = lastScanAttemptMs
        if (last != null && nowMs - last < minScanIntervalMs) return false
        lastScanAttemptMs = nowMs
        return true
    }

    @Synchronized
    fun onConnected() {
        lastScanAttemptMs = null
    }
}
