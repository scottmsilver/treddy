package com.precor.treadmill.ui.screens.running

import androidx.compose.ui.test.assertIsDisplayed
import androidx.compose.ui.test.junit4.createComposeRule
import androidx.compose.ui.test.onNodeWithText
import androidx.test.ext.junit.runners.AndroidJUnit4
import com.precor.treadmill.ui.theme.PrecorTreadmillTheme
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.koin.androidx.compose.koinViewModel

@RunWith(AndroidJUnit4::class)
class IdleCardTest {
    @get:Rule val compose = createComposeRule()

    /** The run screen with nothing running, reached from Resume or a finished walk. */
    @Test
    fun theProgramListShows() {
        compose.setContent { PrecorTreadmillTheme { IdleCard(viewModel = koinViewModel(), onVoice = {}) } }
        compose.onNodeWithText("MY WORKOUTS").assertIsDisplayed()
    }
}
