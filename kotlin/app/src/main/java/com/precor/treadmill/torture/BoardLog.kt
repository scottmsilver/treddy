package com.precor.treadmill.torture

import com.precor.treadmill.data.remote.models.LogResponse
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.intOrNull

/** What the board's own log says about keep-alives and peers (firmware strings, control.rs / ftms.rs). */
object BoardLog {
    private val PEER_MARKERS = listOf("ble: peripheral peer connected", "expiring app deadman", "app deadman expired")

    fun deadmanExpiries(log: LogResponse): Int? = (log.safety["deadman_expiries"] as? JsonPrimitive)?.intOrNull

    fun peerEvents(log: LogResponse): List<String> =
        (log.lines + log.criticalEvents + log.recentEvents).filter { line -> PEER_MARKERS.any { it in line } }.distinct()
}
