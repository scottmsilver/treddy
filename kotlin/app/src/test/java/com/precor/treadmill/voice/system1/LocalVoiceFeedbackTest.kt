package com.precor.treadmill.voice.system1

import org.junit.Assert.assertEquals
import org.junit.Test

class LocalVoiceFeedbackTest {

    @Test
    fun ackEarconPlaysUntilClosedAndReleasesOnce() {
        var played = 0
        var released = 0
        val feedback = LocalVoiceFeedback(
            playEarconAction = { played++ },
            releaseEarconAction = { released++ },
        )
        feedback.playAckEarcon()
        feedback.close()
        feedback.close()
        feedback.playAckEarcon()
        assertEquals(1, played)
        assertEquals(1, released)
    }
}
