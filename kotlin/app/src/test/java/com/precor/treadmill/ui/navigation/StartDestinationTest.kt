package com.precor.treadmill.ui.navigation

import org.junit.Assert.assertEquals
import org.junit.Test

class StartDestinationTest {
    @Test
    fun noServerOpensSetup() {
        assertEquals(Routes.SETUP, startDestinationFor(serverUrl = ""))
    }

    @Test
    fun aRememberedProfileStillOpensThePicker() {
        // The server always remembers the last profile; that must not skip "Who's walking?".
        assertEquals(Routes.PROFILES, startDestinationFor(serverUrl = "https://treadmill.local"))
    }
}
