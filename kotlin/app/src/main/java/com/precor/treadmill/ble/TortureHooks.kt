package com.precor.treadmill.ble

/** One keep-alive write: handed to the link at [sentAtMs], answered or failed at [doneAtMs]. */
data class KeepAliveSample(val sentAtMs: Long, val doneAtMs: Long, val link: String, val error: String?)

/** The board's last state report and when it arrived (engine clock). */
data class TimedFrame(val frame: TreddyBleProtocol.StateNotifyFrame, val atMs: Long)
