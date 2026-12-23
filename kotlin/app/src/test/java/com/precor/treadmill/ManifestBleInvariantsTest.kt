package com.precor.treadmill

import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File

class ManifestBleInvariantsTest {

    @Test
    fun `manifest obeys BLE safety and branding invariants`() {
        val manifest = File("src/main/AndroidManifest.xml").readText()

        assertTrue("Manifest must declare BLUETOOTH_SCAN", manifest.contains("android.permission.BLUETOOTH_SCAN"))
        assertTrue("BLUETOOTH_SCAN must specify neverForLocation", manifest.contains("neverForLocation"))
        assertTrue("Manifest must declare BLUETOOTH_CONNECT for BLE GATT control", manifest.contains("android.permission.BLUETOOTH_CONNECT"))
        assertTrue("Manifest must declare FOREGROUND_SERVICE_CONNECTED_DEVICE", manifest.contains("android.permission.FOREGROUND_SERVICE_CONNECTED_DEVICE"))
        assertTrue("Manifest must mark bluetooth_le feature optional", manifest.contains("android.hardware.bluetooth_le") && manifest.contains("android:required=\"false\""))
        assertTrue("Manifest must mark bluetooth feature optional", manifest.contains("android.hardware.bluetooth\""))


        // Branding guard (#162): user-facing labels use Treddy (never Precor trademark), package ID preserved
        val stringsXml = File("src/main/res/values/strings.xml").readText()
        assertTrue("strings.xml app_name must be Treddy", stringsXml.contains("<string name=\"app_name\">Treddy</string>"))
        assertFalse("Manifest must not hardcode Precor label", manifest.contains("Precor Treadmill"))
    }
}
