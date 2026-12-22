package com.precor.treadmill.torture

import kotlinx.serialization.Serializable

enum class StepState { PENDING, RUNNING, PASS, FAIL, SKIP }

enum class Verdict { PASS, FAIL, INCOMPLETE }

enum class Suite { QUICK, BELT, SOAK, WALKAWAY }

@Serializable
data class StepResult(
    val id: String,
    val name: String,
    val state: StepState,
    val summary: String = "",
    val numbers: Map<String, Double> = emptyMap(),
    val startedMs: Long = 0,
    val endedMs: Long = 0,
)

@Serializable
data class Gap(
    val fromMs: Long,
    val toMs: Long,
    val ms: Long,
    val link: String,
    val duringFault: Boolean,
    /** The link before the gap; differs from [link] when the app changed link across it. */
    val fromLink: String = link,
)

@Serializable
data class KeepAliveSummary(
    val count: Int = 0,
    val failures: Int = 0,
    val p50Ms: Long = 0,
    val p95Ms: Long = 0,
    val maxMs: Long = 0,
    val gaps: List<Gap> = emptyList(),
    val gapsOutsideFaults: Int = 0,
)

@Serializable
data class BoardSummary(
    val expiriesAtStart: Int? = null,
    val expiriesAtEnd: Int? = null,
    val peerEvents: List<String> = emptyList(),
)

@Serializable
data class TortureReport(
    val suite: String,
    val build: String,
    val startedAt: String,
    val endedAt: String,
    val verdict: Verdict,
    val steps: List<StepResult>,
    val keepAlive: KeepAliveSummary,
    val board: BoardSummary,
    val mph: Double = 0.0,
    val notes: List<String> = emptyList(),
)

/** Any failure fails the run; anything skipped leaves it incomplete; only all-pass passes. */
fun verdictOf(steps: List<StepResult>): Verdict = when {
    steps.any { it.state == StepState.FAIL } -> Verdict.FAIL
    steps.isEmpty() || steps.any { it.state != StepState.PASS } -> Verdict.INCOMPLETE
    else -> Verdict.PASS
}
