package com.precor.treadmill.discovery

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File

class BleTreadmillBeaconTest {

    private fun beaconBytes(
        magic: String = "TRDY",
        version: Int = 1,
        flags: Int = 0x01,
        a: Int = 192,
        b: Int = 168,
        c: Int = 1,
        d: Int = 194,
        port: Int = 8000,
        extra: ByteArray = byteArrayOf(),
    ): ByteArray {
        val m = magic.toByteArray(Charsets.US_ASCII)
        return byteArrayOf(
            m[0], m[1], m[2], m[3],
            version.toByte(),
            flags.toByte(),
            a.toByte(), b.toByte(), c.toByte(), d.toByte(),
            ((port ushr 8) and 0xFF).toByte(),
            (port and 0xFF).toByte(),
        ) + extra
    }

    @Test
    fun `parses valid HTTPS beacon with high unsigned IPv4 octets`() {
        val payload = beaconBytes(flags = 0x01, a = 192, b = 168, c = 1, d = 194, port = 8000)
        val result = BleTreadmillBeacon.parse(payload, deviceName = "Precor 9.31")

        assertEquals(
            DiscoveredTreadmill(name = "Precor 9.31", baseUrl = "https://192.168.1.194:8000"),
            result,
        )
    }

    @Test
    fun `parses valid HTTP beacon and boundary unicast address and ports`() {
        val httpPayload = beaconBytes(flags = 0x00, a = 10, b = 0, c = 0, d = 42, port = 8080)
        assertEquals(
            DiscoveredTreadmill(name = "Treddy", baseUrl = "http://10.0.0.42:8080"),
            BleTreadmillBeacon.parse(httpPayload, deviceName = null),
        )

        val highPortPayload = beaconBytes(flags = 0x01, a = 223, b = 255, c = 255, d = 254, port = 65535)
        assertEquals(
            DiscoveredTreadmill(name = "Treddy", baseUrl = "https://223.255.255.254:65535"),
            BleTreadmillBeacon.parse(highPortPayload, deviceName = "   "),
        )

        // Trailing bytes tolerated for forward compatibility
        val extended = beaconBytes(extra = byteArrayOf(0x01, 0x02))
        assertNotNull(BleTreadmillBeacon.parse(extended, deviceName = "Precor 9.31"))
    }

    @Test
    fun `rejects wrong magic, wrong version, truncated payloads, invalid IPv4, and port 0`() {
        assertNull("wrong magic", BleTreadmillBeacon.parse(beaconBytes(magic = "TRDX")))
        assertNull("version 0", BleTreadmillBeacon.parse(beaconBytes(version = 0)))
        assertNull("version 2", BleTreadmillBeacon.parse(beaconBytes(version = 2)))
        assertNull("empty", BleTreadmillBeacon.parse(byteArrayOf()))
        assertNull("truncated 4B", BleTreadmillBeacon.parse("TRDY".toByteArray()))
        assertNull("truncated 11B", BleTreadmillBeacon.parse(beaconBytes().copyOf(11)))

        assertNull("0.0.0.0", BleTreadmillBeacon.parse(beaconBytes(a = 0, b = 0, c = 0, d = 0)))
        assertNull("0.x.x.x", BleTreadmillBeacon.parse(beaconBytes(a = 0, b = 1, c = 2, d = 3)))
        assertNull("loopback", BleTreadmillBeacon.parse(beaconBytes(a = 127, b = 0, c = 0, d = 1)))
        assertNull("multicast 224.0.0.251", BleTreadmillBeacon.parse(beaconBytes(a = 224, b = 0, c = 0, d = 251)))
        assertNull("multicast 239.x", BleTreadmillBeacon.parse(beaconBytes(a = 239, b = 255, c = 255, d = 250)))
        assertNull("reserved 240.x", BleTreadmillBeacon.parse(beaconBytes(a = 240, b = 0, c = 0, d = 1)))
        assertNull("broadcast 255.255.255.255", BleTreadmillBeacon.parse(beaconBytes(a = 255, b = 255, c = 255, d = 255)))

        assertNull("port 0", BleTreadmillBeacon.parse(beaconBytes(port = 0)))
    }

    @Test
    fun `merges and deduplicates BLE and mDNS results by normalized baseUrl`() {
        val ble = listOf(
            DiscoveredTreadmill("Precor 9.31", "https://192.168.1.194:8000/"),
        )
        val mdns = listOf(
            DiscoveredTreadmill("Treddy", "https://192.168.1.194:8000"),
            DiscoveredTreadmill("Pi Zero", "https://192.168.1.14:8000/"),
        )

        val merged = mergeDiscoveredTreadmills(ble, mdns)
        assertEquals(2, merged.size)
        assertEquals(DiscoveredTreadmill("Precor 9.31", "https://192.168.1.194:8000"), merged[0])
        assertEquals(DiscoveredTreadmill("Pi Zero", "https://192.168.1.14:8000"), merged[1])

        // If BLE only has default name and mDNS has a real name for the same URL, keep the richer name
        val enriched = mergeDiscoveredTreadmills(
            bleFound = listOf(DiscoveredTreadmill("Treddy", "https://192.168.1.14:8000")),
            mdnsFound = listOf(DiscoveredTreadmill("Precor Pi", "https://192.168.1.14:8000")),
        )
        assertEquals(1, enriched.size)
        assertEquals("Precor Pi", enriched.single().name)
    }

    @Test
    fun `DHCP recovery selects unambiguous new URL, rejects downgrades and ambiguity, and rate-limits scans`() {
        // Unambiguous DHCP IP change (HTTPS -> HTTPS)
        assertEquals(
            "https://192.168.1.201:8000",
            selectRecoveredServerUrl(
                currentServerUrl = "https://192.168.1.194:8000/",
                discovered = listOf(DiscoveredTreadmill("Precor 9.31", "https://192.168.1.201:8000")),
            ),
        )

        // Same URL -> no change
        assertNull(
            selectRecoveredServerUrl(
                currentServerUrl = "https://192.168.1.194:8000",
                discovered = listOf(DiscoveredTreadmill("Precor 9.31", "https://192.168.1.194:8000/")),
            ),
        )

        // Zero or multiple distinct treadmills -> refuse to guess
        assertNull(selectRecoveredServerUrl("https://192.168.1.194:8000", emptyList()))
        assertNull(
            selectRecoveredServerUrl(
                currentServerUrl = "https://192.168.1.194:8000",
                discovered = listOf(
                    DiscoveredTreadmill("Board A", "https://192.168.1.201:8000"),
                    DiscoveredTreadmill("Board B", "https://192.168.1.202:8000"),
                ),
            ),
        )

        // Security: never silently downgrade https:// to http:// via unauthenticated BLE beacon
        assertNull(
            selectRecoveredServerUrl(
                currentServerUrl = "https://192.168.1.194:8000",
                discovered = listOf(DiscoveredTreadmill("Rogue", "http://192.168.1.201:8000")),
            ),
        )

        // HTTP -> HTTPS upgrade is permitted
        assertEquals(
            "https://192.168.1.201:8000",
            selectRecoveredServerUrl(
                currentServerUrl = "http://192.168.1.194:8000",
                discovered = listOf(DiscoveredTreadmill("Precor 9.31", "https://192.168.1.201:8000")),
            ),
        )

        // Rate-limit gate
        val gate = BleDhcpRecoveryGate(minScanIntervalMs = 30_000L)
        assertFalse("Never scan when connected", gate.shouldScanNow(10_000L, connected = true, savedUrl = "https://192.168.1.194:8000"))
        assertFalse("Never scan with blank URL", gate.shouldScanNow(10_000L, connected = false, savedUrl = ""))
        assertTrue("First disconnected scan allowed", gate.shouldScanNow(10_000L, connected = false, savedUrl = "https://192.168.1.194:8000"))
        assertFalse("Rate-limited within 30s", gate.shouldScanNow(25_000L, connected = false, savedUrl = "https://192.168.1.194:8000"))
        assertTrue("Allowed after 30s", gate.shouldScanNow(40_000L, connected = false, savedUrl = "https://192.168.1.194:8000"))
        gate.onConnected()
        assertTrue("Reset on connect allows immediate recovery after next disconnect", gate.shouldScanNow(45_000L, connected = false, savedUrl = "https://192.168.1.194:8000"))
    }

    @Test
    fun `manifest and scanner obey passive no-pairing BLE permissions contract`() {
        val manifest = File("src/main/AndroidManifest.xml").readText()
        val scanner = File("src/main/java/com/precor/treadmill/discovery/BleTreadmillDiscovery.kt").readText()
        val setup = File("src/main/java/com/precor/treadmill/ui/screens/setup/SetupScreen.kt").readText()

        assertTrue("Manifest must declare BLUETOOTH_SCAN", manifest.contains("android.permission.BLUETOOTH_SCAN"))
        assertTrue("BLUETOOTH_SCAN must specify neverForLocation", manifest.contains("neverForLocation"))
        assertFalse("Must NOT request BLUETOOTH_CONNECT (passive scan only)", manifest.contains("BLUETOOTH_CONNECT"))
        assertFalse("Scanner must never call device.name (requires BLUETOOTH_CONNECT on API 31+)", scanner.contains(".device.name") || scanner.contains(".device?.name"))
        assertTrue("SetupScreen must merge BLE and mDNS discovery", setup.contains("mergeDiscoveredTreadmills("))
    }
}
