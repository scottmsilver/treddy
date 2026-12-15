package com.precor.treadmill.ui.navigation

import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class WakeWordScreenGateTest {
    @Test
    fun listensOnHomeAndRun() {
        assertTrue(wakeWordAllowedOn(Routes.LOBBY))
        assertTrue(wakeWordAllowedOn(Routes.RUNNING))
    }

    @Test
    fun ignoredBeforeAProfileIsPicked() {
        assertFalse(wakeWordAllowedOn(Routes.PROFILES))
        assertFalse(wakeWordAllowedOn(Routes.SETUP))
        assertFalse(wakeWordAllowedOn(null))
    }
}
