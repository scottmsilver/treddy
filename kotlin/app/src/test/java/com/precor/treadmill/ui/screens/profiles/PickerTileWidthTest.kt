package com.precor.treadmill.ui.screens.profiles

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class PickerTileWidthTest {
    @Test
    fun fewTilesStayFullSize() {
        assertEquals(220, pickerTileWidthDp(screenWidthDp = 1280, tileCount = 3, tablet = true))
    }

    @Test
    fun fourTilesShrinkToFitTheTablet() {
        // Two profiles + Guest + Add on a ~1006dp-wide tablet: full 220dp tiles need 1016dp.
        val w = pickerTileWidthDp(screenWidthDp = 1006, tileCount = 4, tablet = true)
        assertTrue("$w", 4 * w + 3 * 24 + 64 <= 1006)
    }

    @Test
    fun manyTilesStopShrinkingAndScroll() {
        assertEquals(170, pickerTileWidthDp(screenWidthDp = 1006, tileCount = 8, tablet = true))
    }

    @Test
    fun phoneTilesNeverShrink() {
        assertEquals(150, pickerTileWidthDp(screenWidthDp = 360, tileCount = 4, tablet = false))
    }
}
