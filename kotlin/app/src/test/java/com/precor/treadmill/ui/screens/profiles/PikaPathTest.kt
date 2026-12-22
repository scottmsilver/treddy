package com.precor.treadmill.ui.screens.profiles

import androidx.compose.ui.geometry.Offset
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class PikaPathTest {

    @Test
    fun noTilesMeansNoVisit() {
        assertTrue(pikaRoute(emptyList(), layerWidth = 1000f, pikaWidth = 70f).isEmpty())
    }

    @Test
    fun itHopsInFromTheLeftAcrossEveryTileInOrderAndOffTheRight() {
        val tiles = listOf(Offset(500f, 300f), Offset(150f, 300f), Offset(850f, 300f))
        val route = pikaRoute(tiles, layerWidth = 1000f, pikaWidth = 70f)
        assertEquals(listOf(-70f, 150f, 500f, 850f, 1070f), route.map { it.x })
        assertTrue(route.all { it.y == 300f })
    }

    @Test
    fun aHopStartsAndEndsOnItsPerchesAndArcsAboveThem() {
        val a = Offset(100f, 300f)
        val b = Offset(400f, 300f)
        assertEquals(a, hopPoint(a, b, 0f, height = 60f))
        assertEquals(b, hopPoint(a, b, 1f, height = 60f))
        val top = hopPoint(a, b, 0.5f, height = 60f)
        assertEquals(250f, top.x, 0.01f)
        assertEquals(240f, top.y, 0.01f) // 60 above the perch line at the midpoint
    }

    @Test
    fun longLegsBreakIntoSeveralHops() {
        assertEquals(1, hopsFor(distance = 200f, pikaWidth = 70f))
        assertEquals(3, hopsFor(distance = 700f, pikaWidth = 70f))
    }
}
