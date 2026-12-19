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
    fun `parses valid HTTP beacon and boundary private LAN address and ports`() {
        val httpPayload = beaconBytes(flags = 0x00, a = 10, b = 0, c = 0, d = 42, port = 8080)
        assertEquals(
            DiscoveredTreadmill(name = "Treddy", baseUrl = "http://10.0.0.42:8080"),
            BleTreadmillBeacon.parse(httpPayload, deviceName = null),
        )

        val highPortPayload = beaconBytes(flags = 0x01, a = 192, b = 168, c = 255, d = 254, port = 65535)
        assertEquals(
            DiscoveredTreadmill(name = "Treddy", baseUrl = "https://192.168.255.254:65535"),
            BleTreadmillBeacon.parse(highPortPayload, deviceName = "   "),
        )

        val rfc1918ClassB = beaconBytes(flags = 0x01, a = 172, b = 16, c = 0, d = 5, port = 8000)
        assertEquals(
            DiscoveredTreadmill(name = "Precor 9.31", baseUrl = "https://172.16.0.5:8000"),
            BleTreadmillBeacon.parse(rfc1918ClassB, deviceName = "Precor 9.31"),
        )

        val linkLocal = beaconBytes(flags = 0x01, a = 169, b = 254, c = 10, d = 20, port = 8000)
        assertEquals(
            DiscoveredTreadmill(name = "Precor 9.31", baseUrl = "https://169.254.10.20:8000"),
            BleTreadmillBeacon.parse(linkLocal, deviceName = "Precor 9.31"),
        )

        // Trailing bytes tolerated for forward compatibility
        val extended = beaconBytes(extra = byteArrayOf(0x01, 0x02))
        assertNotNull(BleTreadmillBeacon.parse(extended, deviceName = "Precor 9.31"))
    }

    @Test
    fun `rejects wrong magic, wrong version, truncated payloads, non-LAN IPv4, and port 0`() {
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

        // Security: reject public / non-LAN IPv4 addresses
        assertNull("public 8.8.8.8", BleTreadmillBeacon.parse(beaconBytes(a = 8, b = 8, c = 8, d = 8)))
        assertNull("public 198.51.100.10", BleTreadmillBeacon.parse(beaconBytes(a = 198, b = 51, c = 100, d = 10)))
        assertNull("outside 172.16/12 (172.15)", BleTreadmillBeacon.parse(beaconBytes(a = 172, b = 15, c = 0, d = 1)))
        assertNull("outside 172.16/12 (172.32)", BleTreadmillBeacon.parse(beaconBytes(a = 172, b = 32, c = 0, d = 1)))
        assertNull("outside 192.168/16", BleTreadmillBeacon.parse(beaconBytes(a = 192, b = 169, c = 1, d = 1)))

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

        // Security: never silently redirect to a public/non-LAN IPv4 address
        assertNull(
            selectRecoveredServerUrl(
                currentServerUrl = "https://192.168.1.194:8000",
                discovered = listOf(DiscoveredTreadmill("External", "https://198.51.100.10:8000")),
            ),
        )
        assertNull(
            selectRecoveredServerUrl(
                currentServerUrl = "https://192.168.1.194:8000",
                discovered = listOf(DiscoveredTreadmill("Public", "https://8.8.8.8:8000")),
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
    fun `manifest, scanner, SetupScreen, and TreadmillViewModel obey BLE safety and lifecycle invariants`() {
        val manifest = File("src/main/AndroidManifest.xml").readText()
        val scanner = File("src/main/java/com/precor/treadmill/discovery/BleTreadmillDiscovery.kt").readText()
        val mdns = File("src/main/java/com/precor/treadmill/discovery/TreadmillDiscovery.kt").readText()
        val setup = File("src/main/java/com/precor/treadmill/ui/screens/setup/SetupScreen.kt").readText()
        val vm = File("src/main/java/com/precor/treadmill/ui/viewmodel/TreadmillViewModel.kt").readText()

        assertTrue("Manifest must declare BLUETOOTH_SCAN", manifest.contains("android.permission.BLUETOOTH_SCAN"))
        assertTrue("BLUETOOTH_SCAN must specify neverForLocation", manifest.contains("neverForLocation"))
        assertTrue("Manifest must declare BLUETOOTH_CONNECT for BLE GATT control", manifest.contains("android.permission.BLUETOOTH_CONNECT"))
        assertTrue("Manifest must declare FOREGROUND_SERVICE_CONNECTED_DEVICE", manifest.contains("android.permission.FOREGROUND_SERVICE_CONNECTED_DEVICE"))
        assertTrue("Manifest must mark bluetooth_le feature optional", manifest.contains("android.hardware.bluetooth_le") && manifest.contains("android:required=\"false\""))
        assertTrue("Manifest must mark bluetooth feature optional", manifest.contains("android.hardware.bluetooth\""))

        assertFalse("Scanner must never call device.name (requires BLUETOOTH_CONNECT on API 31+)", scanner.contains(".device.name") || scanner.contains(".device?.name"))
        assertTrue("scanOnce must dispatch Binder scan ops onto Dispatchers.IO", scanner.contains("Dispatchers.IO"))
        assertTrue("scanOnce must cap grace delay to remaining durationMs", scanner.contains("minOf(MULTI_BEACON_GRACE_MS"))
        assertTrue("BleTreadmillDiscovery.stop must support clearResults = false", scanner.contains("fun stop(clearResults: Boolean = true)") && scanner.contains("if (clearResults)"))
        assertTrue("TreadmillDiscovery.stop must support clearResults = false", mdns.contains("fun stop(clearResults: Boolean = true)") && mdns.contains("if (clearResults)"))

        assertTrue("SetupScreen must merge BLE and mDNS discovery", setup.contains("mergeDiscoveredTreadmills("))
        assertTrue("SetupScreen must wait for BLE permission resolution before auto-connecting", setup.contains("blePermissionResolved"))
        assertTrue("SetupScreen must not auto-connect while user is editing manual URL or connecting", setup.contains("!userEditedUrl") && setup.contains("!connecting"))
        assertTrue("SetupScreen timeout must preserve discovered picker results", setup.contains("bleDiscovery.stop(clearResults = false)") && setup.contains("mdnsDiscovery.stop(clearResults = false)"))

        // Finding #1: serverUrl switch bumps stopGeneration; DHCP recovery rethrows CancellationException & re-checks connected
        val urlCollector = vm.substringAfter("prefs.serverUrl").substringBefore("webSocket.messages.collect")
        assertTrue("serverUrl switch must bump stopGeneration", urlCollector.contains("stopGeneration.incrementAndGet()"))
        val recoveryBlock = vm.substringAfter("bleDiscovery?.let").substringBefore("// --- Message handling ---")
        assertTrue("DHCP recovery must rethrow CancellationException", recoveryBlock.contains("catch (e: CancellationException)") && recoveryBlock.contains("throw e"))
        assertTrue("DHCP recovery must re-check !webSocket.connected.value before setServerUrl", recoveryBlock.contains("if (!webSocket.connected.value && recovered != null)"))

        // Branding guard (#162): user-facing labels use Treddy (never Precor trademark), package ID preserved
        val stringsXml = File("src/main/res/values/strings.xml").readText()
        assertTrue("strings.xml app_name must be Treddy", stringsXml.contains("<string name=\"app_name\">Treddy</string>"))
        assertFalse("Manifest must not hardcode Precor label", manifest.contains("Precor Treadmill"))
        assertFalse("SetupScreen must not display Precor brand name", setup.contains("Precor Treadmill") || setup.contains("Precor 9.31"))
        assertTrue("SetupScreen headline must display Treddy", setup.contains("text = \"Treddy\""))
    }

    @Test
    fun recoveryScanRunsOnlyWhenTheWiFiLinkIsTheOneInUse() {
        // 2026-12-18: 6,148 five-second scans on the tablet, all in a BLE mode, all for nothing.
        for (mode in listOf("ble_auto", "ble_direct", "ble_bridge")) {
            assertFalse(mode, dhcpRecoveryApplies(hasBleTransport = true, transportMode = mode))
        }
        assertTrue(dhcpRecoveryApplies(hasBleTransport = true, transportMode = "wifi_legacy"))
        assertTrue(dhcpRecoveryApplies(hasBleTransport = false, transportMode = "ble_auto"))
    }
}
