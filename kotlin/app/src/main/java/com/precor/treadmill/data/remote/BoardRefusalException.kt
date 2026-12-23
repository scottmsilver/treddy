package com.precor.treadmill.data.remote

/** The board refused a request: [code] is the HTTP-style status, [body] the `{"error": ...}` JSON. */
class BoardRefusalException(val code: Int, val body: String) : RuntimeException("HTTP $code")
