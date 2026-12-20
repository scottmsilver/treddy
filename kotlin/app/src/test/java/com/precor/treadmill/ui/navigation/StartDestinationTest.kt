package com.precor.treadmill.ui.navigation

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class StartDestinationTest {
    @Test
    fun theAppAlwaysOpensThePicker() {
        // No server URL to configure, and the server's remembered profile must not skip "Who's walking?".
        assertEquals(Routes.PROFILES, startDestination())
    }

    @Test
    fun thereIsNoSetupRoute() {
        assertTrue(Routes::class.java.declaredFields.none { it.name == "SETUP" })
    }
}
