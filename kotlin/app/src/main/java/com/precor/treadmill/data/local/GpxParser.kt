package com.precor.treadmill.data.local

import com.precor.treadmill.data.remote.models.Interval
import com.precor.treadmill.data.remote.models.Program
import org.xml.sax.Attributes
import org.xml.sax.InputSource
import org.xml.sax.helpers.DefaultHandler
import java.io.ByteArrayInputStream
import javax.xml.parsers.SAXParserFactory
import kotlin.math.abs
import kotlin.math.atan2
import kotlin.math.cos
import kotlin.math.roundToInt
import kotlin.math.sin
import kotlin.math.sqrt

/**
 * Parses a GPX route file into a treadmill [Program] of at most [MAX_INTERVALS] (24) incline
 * intervals, matching the board's `program_core::gpx` rules:
 * - Rejects `<!DOCTYPE` / `<!ENTITY` (XXE-safe)
 * - Extracts `gpx/trk/trkseg/trkpt(lat,lon)/ele`
 * - Computes Haversine horizontal distance + grade
 * - Merges adjacent segments shorter than 100 m or with matching rounded grade
 * - Compacts pairwise down to `<= 24` intervals
 * - Clamps incline to `0.0..15.0%` in `0.5%` steps, base speed `3.1 mph`
 */
object GpxParser {

    const val MAX_INTERVALS = 24
    private const val MERGE_M = 100.0
    private const val MIN_SEGMENT_M = 1.0
    private const val EARTH_R = 6_371_000.0
    private const val BASE_SPEED_MPH = 3.1
    private const val BASE_SPEED_MPS = BASE_SPEED_MPH * 0.44704
    private const val ELE_LIMIT = 100_000.0

    private data class TrackPoint(val lat: Double, val lon: Double, val ele: Double)
    private data class Segment(var distM: Double, var elevGainM: Double)

    fun parse(gpxBytes: ByteArray, defaultName: String = "GPX Route"): Result<Program> {
        if (gpxBytes.isEmpty()) {
            return Result.failure(IllegalArgumentException("GPX file is empty"))
        }
        val textPreview = gpxBytes.toString(Charsets.UTF_8)
        if (textPreview.contains("<!DOCTYPE", ignoreCase = true) ||
            textPreview.contains("<!ENTITY", ignoreCase = true)
        ) {
            return Result.failure(IllegalArgumentException("GPX file may not contain a DOCTYPE or entities"))
        }

        val points = mutableListOf<TrackPoint>()
        var trackName: String? = null

        try {
            val factory = SAXParserFactory.newInstance().apply {
                isNamespaceAware = false
                runCatching { setFeature("http://apache.org/xml/features/disallow-doctype-decl", true) }
                runCatching { setFeature("http://xml.org/sax/features/external-general-entities", false) }
                runCatching { setFeature("http://xml.org/sax/features/external-parameter-entities", false) }
            }
            val parser = factory.newSAXParser()
            parser.parse(
                InputSource(ByteArrayInputStream(gpxBytes)),
                object : DefaultHandler() {
                    private val stack = ArrayDeque<String>()
                    private var curLat: Double? = null
                    private var curLon: Double? = null
                    private var curEle: Double? = null
                    private val textBuf = StringBuilder()

                    override fun startElement(
                        uri: String?,
                        localName: String?,
                        qName: String?,
                        attributes: Attributes?,
                    ) {
                        val tag = (qName ?: localName ?: "").lowercase()
                        stack.addLast(tag)
                        textBuf.setLength(0)
                        if (tag == "trkpt" && attributes != null) {
                            curLat = attributes.getValue("lat")?.trim()?.toDoubleOrNull()
                            curLon = attributes.getValue("lon")?.trim()?.toDoubleOrNull()
                            curEle = null
                        }
                    }

                    override fun characters(ch: CharArray, start: Int, length: Int) {
                        val cur = stack.lastOrNull()
                        if (cur == "ele" || cur == "name") {
                            textBuf.append(ch, start, length)
                        }
                    }

                    override fun endElement(uri: String?, localName: String?, qName: String?) {
                        val tag = (qName ?: localName ?: "").lowercase()
                        val text = textBuf.toString().trim()
                        if (tag == "name" && trackName.isNullOrBlank() && text.isNotBlank()) {
                            if (stack.size >= 2 && (stack[stack.size - 2] == "trk" || stack[stack.size - 2] == "metadata")) {
                                trackName = text.take(40)
                            }
                        } else if (tag == "ele" && stack.size >= 2 && stack[stack.size - 2] == "trkpt") {
                            curEle = text.toDoubleOrNull()
                        } else if (tag == "trkpt") {
                            val lat = curLat
                            val lon = curLon
                            val ele = curEle
                            if (lat != null && lon != null && ele != null &&
                                lat in -90.0..90.0 && lon in -180.0..180.0 &&
                                abs(ele) <= ELE_LIMIT
                            ) {
                                points += TrackPoint(lat, lon, ele)
                            }
                            curLat = null
                            curLon = null
                            curEle = null
                        }
                        if (stack.isNotEmpty()) stack.removeLast()
                        textBuf.setLength(0)
                    }
                },
            )
        } catch (t: Throwable) {
            return Result.failure(IllegalArgumentException("GPX file is not well-formed XML: ${t.message}", t))
        }

        if (points.size < 2) {
            return Result.failure(IllegalArgumentException("GPX file needs at least 2 points with elevation data"))
        }

        val rawSegments = mutableListOf<Segment>()
        for (i in 1 until points.size) {
            val a = points[i - 1]
            val b = points[i]
            val dist = haversineMeters(a.lat, a.lon, b.lat, b.lon)
            if (dist < MIN_SEGMENT_M) continue
            rawSegments += Segment(dist, b.ele - a.ele)
        }
        if (rawSegments.isEmpty()) {
            return Result.failure(IllegalArgumentException("No valid segments found in GPX"))
        }

        // Merge short segments (< 100 m) into previous or accumulator
        val merged = mutableListOf<Segment>()
        for (seg in rawSegments) {
            val last = merged.lastOrNull()
            if (last == null) {
                merged += seg
            } else if (last.distM < MERGE_M) {
                last.distM += seg.distM
                last.elevGainM += seg.elevGainM
            } else {
                val lastInc = segmentInclinePct(last)
                val curInc = segmentInclinePct(seg)
                if (seg.distM < MERGE_M || abs(lastInc - curInc) < 0.01) {
                    last.distM += seg.distM
                    last.elevGainM += seg.elevGainM
                } else {
                    merged += seg
                }
            }
        }

        // Compact pairwise until <= MAX_INTERVALS
        while (merged.size > MAX_INTERVALS) {
            val compacted = mutableListOf<Segment>()
            var i = 0
            while (i < merged.size) {
                if (i + 1 < merged.size) {
                    val a = merged[i]
                    val b = merged[i + 1]
                    compacted += Segment(a.distM + b.distM, a.elevGainM + b.elevGainM)
                    i += 2
                } else {
                    compacted += merged[i]
                    i++
                }
            }
            merged.clear()
            merged.addAll(compacted)
        }

        val intervals = merged.mapIndexed { idx, seg ->
            val inc = segmentInclinePct(seg)
            val durSec = (seg.distM / BASE_SPEED_MPS).roundToInt().coerceAtLeast(10)
            val label = when {
                inc >= 8.0 -> "Steep Climb"
                inc >= 4.0 -> "Climb"
                inc >= 1.5 -> "Rolling Hill"
                else -> "Flat ${idx + 1}"
            }
            Interval(
                name = label.take(16),
                duration = durSec.toDouble(),
                speed = BASE_SPEED_MPH,
                incline = inc,
            )
        }

        val name = trackName?.ifBlank { null } ?: defaultName.take(40)
        return Result.success(Program(name = name, manual = false, intervals = intervals))
    }

    private fun segmentInclinePct(seg: Segment): Double {
        if (seg.distM <= 0.0) return 0.0
        val gradePct = (seg.elevGainM / seg.distM) * 100.0
        val clamped = gradePct.coerceIn(0.0, 15.0)
        return (clamped * 2.0).roundToInt() / 2.0
    }

    private fun haversineMeters(lat1: Double, lon1: Double, lat2: Double, lon2: Double): Double {
        val dLat = Math.toRadians(lat2 - lat1)
        val dLon = Math.toRadians(lon2 - lon1)
        val rLat1 = Math.toRadians(lat1)
        val rLat2 = Math.toRadians(lat2)
        val sinDLat = sin(dLat / 2.0)
        val sinDLon = sin(dLon / 2.0)
        val a = sinDLat * sinDLat + cos(rLat1) * cos(rLat2) * sinDLon * sinDLon
        val c = 2.0 * atan2(sqrt(a), sqrt((1.0 - a).coerceAtLeast(0.0)))
        return EARTH_R * c
    }
}
