package com.precor.treadmill.data.sync

import com.precor.treadmill.di.AppJson
import java.io.IOException
import kotlinx.serialization.encodeToString
import okhttp3.HttpUrl
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody
import okhttp3.RequestBody.Companion.toRequestBody

/** An HTTP answer that isn't success. [word] is the server's `error`, if it sent one. */
class SyncFailure(val code: Int, val word: String?, val retryAfterSec: Long?) :
    IOException("server answered $code ${word.orEmpty()}")

/** The calls of docs/sync/device-api.json. Blocking. Nothing here logs: requests carry the key. */
class SyncApi(private val base: HttpUrl, client: OkHttpClient) {
    // A redirect would carry what we send somewhere we didn't choose.
    private val client = client.newBuilder().followRedirects(false).followSslRedirects(false).build()

    fun startTreadmill(name: String, people: List<WirePerson>): PairingStarted =
        decode(call("POST", listOf("pairings"), null, body(TreadmillPairing("treadmill", name, people))))

    fun startPhone(key: String, localId: String): PairingStarted =
        decode(call("POST", listOf("pairings"), key, body(PhonePairing("phone", localId))))

    fun poll(key: String, id: String): PairingState = decode(call("GET", listOf("pairings", id), key))

    fun putPeople(key: String, people: List<WirePerson>): PeopleReply =
        decode(call("PUT", listOf("people"), key, body(People(people))))

    fun postRuns(key: String, localId: String, runs: List<Run>): RunsReply =
        decode(call("POST", listOf("runs"), key, body(Runs(localId, runs))))

    fun leave(key: String) {
        call("DELETE", listOf("treadmill"), key)
    }

    private inline fun <reified T> body(value: T): RequestBody =
        AppJson.encodeToString(value).toByteArray().toRequestBody("application/json".toMediaType())

    private inline fun <reified T> decode(text: String): T = try {
        AppJson.decodeFromString<T>(text)
    } catch (e: IllegalArgumentException) {
        // Perhaps a sign-in page from whatever is in between.
        throw IOException("unreadable answer")
    }

    private fun call(method: String, path: List<String>, key: String?, body: RequestBody? = null): String {
        val url = base.newBuilder().addPathSegment("v1").apply { path.forEach(::addPathSegment) }.build()
        val request = Request.Builder().url(url).method(method, body)
        if (key != null) request.header("Authorization", "Bearer $key")
        client.newCall(request.build()).execute().use { response ->
            val text = response.body?.string().orEmpty()
            if (response.isSuccessful) return text
            val word = runCatching { AppJson.decodeFromString<ErrorReply>(text).error }.getOrNull()
            throw SyncFailure(response.code, word, response.header("Retry-After")?.toLongOrNull())
        }
    }
}
