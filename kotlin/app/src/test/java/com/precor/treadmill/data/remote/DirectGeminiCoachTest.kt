package com.precor.treadmill.data.remote

import com.jakewharton.retrofit2.converter.kotlinx.serialization.asConverterFactory
import com.precor.treadmill.data.remote.models.AppConfig
import com.precor.treadmill.di.AppJson
import com.precor.treadmill.voice.FunctionBridge
import kotlinx.coroutines.launch
import kotlinx.coroutines.runBlocking
import kotlinx.serialization.json.JsonNull
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import java.util.concurrent.atomic.AtomicLong
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.mockwebserver.Dispatcher
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okhttp3.mockwebserver.RecordedRequest
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import retrofit2.Retrofit
import java.util.concurrent.CopyOnWriteArrayList

/**
 * End-to-end JVM unit tests for offboarded Android-direct Gemini Coach,
 * Workout Generation, and Voice FunctionBridge execution.
 */
class DirectGeminiCoachTest {

    private lateinit var treadmillServer: MockWebServer
    private lateinit var geminiServer: MockWebServer
    private lateinit var api: TreadmillApi
    private lateinit var geminiClient: GeminiDirectClient

    private val treadmillRequests = CopyOnWriteArrayList<Pair<String, String>>()
    private val geminiRequests = CopyOnWriteArrayList<RecordedRequest>()

    @Before
    fun setUp() {
        treadmillRequests.clear()
        geminiRequests.clear()

        treadmillServer = MockWebServer()
        geminiServer = MockWebServer()
        treadmillServer.start()
        geminiServer.start()

        val httpClient = OkHttpClient()
        api = Retrofit.Builder()
            .baseUrl(treadmillServer.url("/"))
            .client(
                httpClient.newBuilder()
                    .addInterceptor { chain ->
                        // Rewrite MOTION_LANE / STOP_LANE placeholders to MockWebServer, matching AppModule.
                        val orig = chain.request().url.toString()
                        val rewritten = orig
                            .replace("$MOTION_LANE/", treadmillServer.url("/").toString())
                            .replace("$STOP_LANE/", treadmillServer.url("/").toString())
                        chain.proceed(chain.request().newBuilder().url(rewritten).build())
                    }
                    .build()
            )
            .addConverterFactory(AppJson.asConverterFactory("application/json".toMediaType()))
            .build()
            .create(TreadmillApi::class.java)

        geminiClient = GeminiDirectClient(
            okHttpClient = httpClient,
            json = AppJson,
            baseUrl = geminiServer.url("/").toString().trimEnd('/'),
        )
    }

    @After
    fun tearDown() {
        treadmillServer.shutdown()
        geminiServer.shutdown()
    }

    @Test
    fun `esp32 501 on chat falls back to direct gemini and applies speed via standard treadmill api`() = runBlocking {
        treadmillServer.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                val body = request.body.readUtf8()
                treadmillRequests += (request.path.orEmpty() to body)
                return when (request.path) {
                    "/api/chat" -> MockResponse()
                        .setResponseCode(501)
                        .setBody("""{"ok":false,"error":"coach runs on companion app"}""")
                    "/api/speed" -> MockResponse()
                        .setResponseCode(200)
                        .setBody("""{"type":"status","proxy":false,"emulate":true,"emu_speed":35,"emu_speed_mph":3.5,"emu_incline":0.0,"treadmill_connected":true}""")
                    else -> MockResponse().setResponseCode(404).setBody("""{"ok":false}""")
                }
            }
        }

        val geminiBodies = ArrayDeque(
            listOf(
                // Round 1: Gemini requests set_speed(mph=3.5)
                """{"candidates":[{"content":{"role":"model","parts":[{"functionCall":{"name":"set_speed","args":{"mph":3.5}}}]}}]}""",
                // Round 2: Gemini confirms after receiving functionResponse
                """{"candidates":[{"content":{"role":"model","parts":[{"text":"Bumped you up to 3.5 mph!"}]}}]}""",
            )
        )
        geminiServer.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                geminiRequests += request
                return MockResponse().setResponseCode(200).setBody(geminiBodies.removeFirst())
            }
        }

        val executor = TreadmillToolExecutor(
            api = api,
            workoutGenerator = { desc -> geminiClient.generateWorkout("AIzaSyTestKey", "gemini-2.5-flash", desc) },
        )
        val directCoach = DirectGeminiCoach(
            geminiClient = geminiClient,
            toolExecutor = executor,
            apiKeyProvider = { "AIzaSyTestKey" },
            chatModelProvider = { "gemini-2.5-flash" },
            smartassProvider = { false },
            stateContextProvider = { "Speed: 2.0 mph\nIncline: 0.0%" },
        )
        val chat = CoachChat(api = api, json = AppJson, directCoach = directCoach::send)

        val outcome = chat.send("speed up to 3.5")

        assertTrue("Expected Reply, got $outcome", outcome is CoachOutcome.Reply)
        outcome as CoachOutcome.Reply
        assertEquals("Bumped you up to 3.5 mph!", outcome.text)
        assertEquals(1, outcome.actions.size)
        assertEquals("set_speed", outcome.actions.single().name)

        // Verify Gemini was called with x-goog-api-key header (NOT query param)
        assertEquals(2, geminiRequests.size)
        geminiRequests.forEach { req ->
            assertEquals("AIzaSyTestKey", req.getHeader("x-goog-api-key"))
            assertFalse("API key must not appear in URL", req.path.orEmpty().contains("AIzaSyTestKey"))
        }

        // Verify standard /api/speed was called on treadmill (NEVER /api/tool)
        assertTrue(treadmillRequests.any { it.first == "/api/speed" && "3.5" in it.second })
        assertFalse(treadmillRequests.any { it.first == "/api/tool" })
    }

    @Test
    fun `pi 200 on chat takes precedence even when local android key is configured`() = runBlocking {
        treadmillServer.enqueue(
            MockResponse()
                .setResponseCode(200)
                .setBody("""{"text":"Pi handled it!","actions":[]}""")
        )

        var directCalled = false
        val chat = CoachChat(
            api = api,
            json = AppJson,
            directCoach = {
                directCalled = true
                CoachOutcome.Reply("direct", emptyList())
            },
        )

        val outcome = chat.send("hello")

        assertTrue(outcome is CoachOutcome.Reply)
        assertEquals("Pi handled it!", (outcome as CoachOutcome.Reply).text)
        assertFalse("Direct coach must not run when Pi answers 200", directCalled)
    }

    @Test
    fun `esp32 501 without local android key returns helpful unconfigured outcome`() = runBlocking {
        treadmillServer.enqueue(
            MockResponse()
                .setResponseCode(501)
                .setBody("""{"ok":false,"error":"coach runs on companion app"}""")
        )

        val executor = TreadmillToolExecutor(api = api)
        val directCoach = DirectGeminiCoach(
            geminiClient = geminiClient,
            toolExecutor = executor,
            apiKeyProvider = { "" },
            chatModelProvider = { "gemini-2.5-flash" },
            smartassProvider = { false },
            stateContextProvider = { "" },
        )
        val chat = CoachChat(api = api, json = AppJson, directCoach = directCoach::send)

        val outcome = chat.send("make a workout")

        assertTrue("Expected Unconfigured, got $outcome", outcome is CoachOutcome.Unconfigured)
        assertTrue("Should mention Settings", outcome.toastText().contains("Settings", ignoreCase = true))
        assertEquals(0, geminiRequests.size)
    }

    @Test
    fun `direct workout generation clamps unsafe values and loads via standard program load endpoint`() = runBlocking {
        treadmillServer.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                val body = request.body.readUtf8()
                treadmillRequests += (request.path.orEmpty() to body)
                return when (request.path) {
                    "/api/program/load", "/api/program/start" -> MockResponse()
                        .setResponseCode(200)
                        .setBody("""{"type":"program","running":true,"paused":false,"completed":false,"current_interval":0,"interval_elapsed":0,"total_elapsed":0,"total_duration":300}""")
                    else -> MockResponse().setResponseCode(404)
                }
            }
        }
        // Return an intentionally out-of-bounds workout wrapped in markdown fences
        geminiServer.enqueue(
            MockResponse().setResponseCode(200).setBody(
                """{"candidates":[{"content":{"role":"model","parts":[{"text":"```json\n{\"name\":\"Hill Blast\",\"intervals\":[{\"name\":\"Warmup\",\"duration\":5,\"speed\":25.0,\"incline\":22.3},{\"name\":\"Cooldown\",\"duration\":120,\"speed\":2.5,\"incline\":0.0}]}\n```"}]}}]}"""
            )
        )

        val executor = TreadmillToolExecutor(
            api = api,
            workoutGenerator = { desc -> geminiClient.generateWorkout("AIzaSyTestKey", "gemini-2.5-flash", desc) },
        )

        val result = executor.execute(
            "start_workout",
            mapOf("description" to JsonPrimitive("10 min hill workout")),
        )

        assertTrue("Expected started summary, got: $result", result.startsWith("Started 'Hill Blast'"))
        val loadReq = treadmillRequests.single { it.first == "/api/program/load" }
        // Speed clamped to 12.0, incline clamped to 15.0, duration clamped to >= 10
        assertFalse("Unsafe speed 25 must be clamped", "25.0" in loadReq.second)
        assertTrue("Speed clamped to 12.0", "12.0" in loadReq.second)
        assertTrue("Incline clamped to 15.0", "15.0" in loadReq.second)
        assertTrue("Duration clamped to 10", "10" in loadReq.second)
        assertTrue("start_workout with description must also call /api/program/start", treadmillRequests.any { it.first == "/api/program/start" })
        assertFalse("Must not call ESP32 /api/program/generate", treadmillRequests.any { it.first == "/api/program/generate" })
    }

    @Test
    fun `function bridge in offboarded mode routes voice tools to standard endpoints without api tool`() = runBlocking {
        treadmillServer.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                val body = request.body.readUtf8()
                treadmillRequests += (request.path.orEmpty() to body)
                return when (request.path) {
                    "/api/incline" -> MockResponse()
                        .setResponseCode(200)
                        .setBody("""{"type":"status","proxy":false,"emulate":true,"emu_speed":0,"emu_speed_mph":0.0,"emu_incline":4.5,"treadmill_connected":true}""")
                    "/api/program/stop" -> MockResponse()
                        .setResponseCode(200)
                        .setBody("""{"type":"program","running":false,"paused":false,"completed":false,"current_interval":0,"interval_elapsed":0,"total_elapsed":0,"total_duration":0}""")
                    else -> MockResponse().setResponseCode(501).setBody("""{"ok":false}""")
                }
            }
        }

        val executor = TreadmillToolExecutor(api = api)
        val bridge = FunctionBridge(
            api = api,
            directExecutor = executor,
            preferDirect = true,
        )

        val inclineResult = bridge.execute("set_incline", mapOf("incline" to JsonPrimitive(4.6)))
        val stopResult = bridge.execute("stop_treadmill", emptyMap())

        assertTrue("Incline snapped to 4.5%: ${inclineResult.response}", "4.5" in inclineResult.response)
        assertTrue("Stop confirmed: ${stopResult.response}", "stop" in stopResult.response.lowercase())
        assertTrue(treadmillRequests.any { it.first == "/api/incline" && "4.5" in it.second })
        assertTrue(treadmillRequests.any { it.first == "/api/program/stop" })
        assertFalse("Offboarded FunctionBridge must not call /api/tool", treadmillRequests.any { it.first == "/api/tool" })
    }

    @Test
    fun `function bridge falls back to standard endpoints when api tool returns 501`() = runBlocking {
        treadmillServer.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                val body = request.body.readUtf8()
                treadmillRequests += (request.path.orEmpty() to body)
                return when (request.path) {
                    "/api/tool" -> MockResponse().setResponseCode(501).setBody("""{"ok":false}""")
                    "/api/speed" -> MockResponse()
                        .setResponseCode(200)
                        .setBody("""{"type":"status","proxy":false,"emulate":true,"emu_speed":40,"emu_speed_mph":4.0,"emu_incline":0.0,"treadmill_connected":true}""")
                    else -> MockResponse().setResponseCode(404)
                }
            }
        }

        val bridge = FunctionBridge(
            api = api,
            directExecutor = TreadmillToolExecutor(api = api),
            preferDirect = false,
        )

        val result = bridge.execute("set_speed", mapOf("mph" to JsonPrimitive(4.0)))

        assertTrue("Expected speed confirmation, got: ${result.response}", "4.0" in result.response)
        assertTrue(treadmillRequests.any { it.first == "/api/tool" })
        assertTrue(treadmillRequests.any { it.first == "/api/speed" })
    }

    @Test
    fun `coach chat remembers offboarded 501 until resetServerMode switches back to Pi`() = runBlocking {
        var chatPosts = 0
        treadmillServer.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                if (request.path == "/api/chat") {
                    chatPosts++
                    return if (chatPosts == 1) {
                        MockResponse().setResponseCode(501).setBody("""{"ok":false,"error":"coach runs on companion app"}""")
                    } else {
                        MockResponse().setResponseCode(200).setBody("""{"text":"Pi reply","actions":[]}""")
                    }
                }
                return MockResponse().setResponseCode(404)
            }
        }

        var directCalls = 0
        val chat = CoachChat(
            api = api,
            json = AppJson,
            directCoach = {
                directCalls++
                CoachOutcome.Reply("Direct #$directCalls", emptyList())
            },
        )

        // First call sees 501 and falls back to direct
        val first = chat.send("one")
        assertEquals("Direct #1", first.toastText())
        assertEquals(1, chatPosts)

        // Second call goes straight to direct without re-hitting ESP32 /api/chat
        val second = chat.send("two")
        assertEquals("Direct #2", second.toastText())
        assertEquals(1, chatPosts)

        // Switching servers resets mode so Pi /api/chat takes precedence again
        chat.resetServerMode()
        val third = chat.send("three")
        assertEquals("Pi reply", third.toastText())
        assertEquals(2, chatPosts)
    }

    @Test
    fun `direct extractIntent recovers actions excluding already executed tools`() = runBlocking {
        geminiServer.enqueue(
            MockResponse().setResponseCode(200).setBody(
                """{"candidates":[{"content":{"role":"model","parts":[{"text":"[{\"name\":\"set_speed\",\"args\":{\"mph\":5.0}},{\"name\":\"pause\",\"args\":{}}]"}]}}]}"""
            )
        )

        val calls = geminiClient.extractIntent(
            apiKey = "AIzaSyTestKey",
            model = "gemini-2.5-flash",
            narration = "Setting speed to 5 and pausing the program.",
            alreadyExecuted = listOf("set_speed"),
        )

        assertEquals(1, calls.size)
        assertEquals("pause_program", calls.single().name)
    }

    @Test
    fun `tool executor handles pause resume skip extend and generate without starting`() = runBlocking {
        var pausedState = false
        treadmillServer.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                val body = request.body.readUtf8()
                treadmillRequests += (request.path.orEmpty() to body)
                return when (request.requestUrl?.encodedPath) {
                    "/api/program" -> MockResponse().setResponseCode(200).setBody(
                        """{"type":"program","running":true,"paused":$pausedState,"completed":false,"current_interval":0,"interval_elapsed":10,"total_elapsed":10,"total_duration":300}"""
                    )
                    "/api/program/pause" -> {
                        pausedState = !pausedState
                        MockResponse().setResponseCode(200).setBody(
                            """{"type":"program","running":true,"paused":$pausedState,"completed":false,"current_interval":0,"interval_elapsed":10,"total_elapsed":10,"total_duration":300}"""
                        )
                    }
                    "/api/program/skip" -> MockResponse().setResponseCode(200).setBody(
                        """{"type":"program","running":true,"paused":false,"completed":false,"current_interval":1,"interval_elapsed":0,"total_elapsed":60,"total_duration":300,"program":{"name":"Test","intervals":[{"name":"Warmup","duration":60,"speed":3.0,"incline":0.0},{"name":"Sprint","duration":60,"speed":7.0,"incline":1.0}]}}"""
                    )
                    "/api/program/extend" -> MockResponse().setResponseCode(200).setBody(
                        """{"type":"program","running":true,"paused":false,"completed":false,"current_interval":1,"interval_elapsed":0,"total_elapsed":60,"total_duration":360}"""
                    )
                    "/api/program/load" -> MockResponse().setResponseCode(200).setBody(
                        """{"type":"program","running":false,"paused":false,"completed":false,"current_interval":0,"interval_elapsed":0,"total_elapsed":0,"total_duration":600}"""
                    )
                    else -> MockResponse().setResponseCode(404)
                }
            }
        }
        geminiServer.enqueue(
            MockResponse().setResponseCode(200).setBody(
                """{"candidates":[{"content":{"role":"model","parts":[{"text":"{\"name\":\"Tempo Run\",\"intervals\":[{\"name\":\"Warmup\",\"duration\":300,\"speed\":3.0,\"incline\":0.0},{\"name\":\"Cooldown\",\"duration\":300,\"speed\":2.5,\"incline\":0.0}]}"}]}}]}"""
            )
        )

        val executor = TreadmillToolExecutor(
            api = api,
            workoutGenerator = { desc -> geminiClient.generateWorkout("AIzaSyTestKey", "gemini-2.5-flash", desc) },
        )

        assertEquals("Program paused", executor.execute("pause_program", emptyMap()))
        assertEquals("Program resumed", executor.execute("resume_program", emptyMap()))
        assertEquals("Skipped to: Sprint", executor.execute("skip_interval", emptyMap()))
        assertTrue(executor.execute("extend_interval", mapOf("seconds" to JsonPrimitive(60))).contains("+60s"))

        val genMsg = executor.execute("generate_workout", mapOf("description" to JsonPrimitive("10 min tempo")))
        assertTrue("Expected Tempo Run summary: $genMsg", "Tempo Run" in genMsg)
        assertTrue(treadmillRequests.any { it.first == "/api/program/load" })
        assertFalse("generate_workout must load without starting", treadmillRequests.any { it.first == "/api/program/start" })
    }

    @Test
    fun `finding 1 - stop during in-flight coach call refuses motion commands while still allowing stop`() = runBlocking {
        val stopGen = AtomicLong(1L)
        treadmillServer.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                treadmillRequests += (request.path.orEmpty() to request.body.readUtf8())
                return MockResponse().setResponseCode(200).setBody("""{"type":"program","running":false,"paused":false,"completed":false,"current_interval":0,"interval_elapsed":0,"total_elapsed":0,"total_duration":0}""")
            }
        }
        val geminiBodies = ArrayDeque(
            listOf(
                // While this call is in flight, rider presses Stop!
                """{"candidates":[{"content":{"role":"model","parts":[{"functionCall":{"name":"set_speed","args":{"mph":5.0}}}]}}]}""",
                """{"candidates":[{"content":{"role":"model","parts":[{"text":"Stopped, so I left the belt alone."}]}}]}""",
                // Next turn: stop_treadmill is STILL allowed even if stopGen bumps in flight
                """{"candidates":[{"content":{"role":"model","parts":[{"functionCall":{"name":"stop_treadmill","args":{}}}]}}]}""",
                """{"candidates":[{"content":{"role":"model","parts":[{"text":"Belt stopped."}]}}]}""",
            )
        )
        var callIndex = 0
        geminiServer.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                callIndex++
                if (callIndex == 1 || callIndex == 3) {
                    stopGen.incrementAndGet() // simulate rider pressing Stop while Gemini is in flight
                }
                return MockResponse().setResponseCode(200).setBody(geminiBodies.removeFirst())
            }
        }

        val executor = TreadmillToolExecutor(api = api)
        val coach = DirectGeminiCoach(
            geminiClient = geminiClient,
            toolExecutor = executor,
            apiKeyProvider = { "AIzaSyTestKey" },
            chatModelProvider = { "gemini-2.5-flash" },
            smartassProvider = { false },
            stateContextProvider = { "" },
            stopGenerationProvider = { stopGen.get() },
        )

        val motionOutcome = coach.send("speed up to 5")
        assertTrue(motionOutcome is CoachOutcome.Reply)
        assertFalse("Delayed set_speed must NEVER hit /api/speed after Stop", treadmillRequests.any { it.first == "/api/speed" })
        assertTrue(
            "Action result must explain refusal",
            (motionOutcome as CoachOutcome.Reply).actions.single().result.contains("stopped", ignoreCase = true),
        )

        val stopOutcome = coach.send("stop now")
        assertTrue(stopOutcome is CoachOutcome.Reply)
        assertTrue("stop_treadmill must still execute even after stopGen bump", treadmillRequests.any { it.first == "/api/program/stop" })
    }

    @Test
    fun `finding 2 - pause and resume fail closed when program state cannot be fetched`() = runBlocking {
        treadmillServer.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                treadmillRequests += (request.path.orEmpty() to request.body.readUtf8())
                return MockResponse().setResponseCode(500).setBody("""{"ok":false}""")
            }
        }

        val executor = TreadmillToolExecutor(api = api)
        val pauseRes = executor.execute("pause_program", emptyMap())
        val resumeRes = executor.execute("resume_program", emptyMap())

        assertFalse(
            "Must NOT call /api/program/pause when getProgram fails",
            treadmillRequests.any { it.first.substringBefore('?') == "/api/program/pause" },
        )
        assertTrue("Pause refusal should explain safety check: $pauseRes", "unable" in pauseRes.lowercase() || "refused" in pauseRes.lowercase())
        assertTrue("Resume refusal should explain safety check: $resumeRes", "unable" in resumeRes.lowercase() || "refused" in resumeRes.lowercase())
    }

    @Test
    fun `finding 3 - load_workout only auto-starts when start is omitted or explicitly boolean true`() = runBlocking {
        treadmillServer.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                treadmillRequests += (request.path.orEmpty() to request.body.readUtf8())
                return when (request.path) {
                    "/api/workouts/w1/load" -> MockResponse().setResponseCode(200)
                        .setBody("""{"ok":true,"program":{"name":"Hills","intervals":[{"name":"W","duration":60,"speed":3.0,"incline":2.0}]}}""")
                    "/api/program/start" -> MockResponse().setResponseCode(200)
                        .setBody("""{"type":"program","running":true,"paused":false,"completed":false,"current_interval":0,"interval_elapsed":0,"total_elapsed":0,"total_duration":60}""")
                    else -> MockResponse().setResponseCode(404)
                }
            }
        }

        val executor = TreadmillToolExecutor(api = api)
        // Explicit start: 0, start: null, start: "true" must NOT start belt
        executor.execute("load_workout", mapOf("id" to JsonPrimitive("w1"), "start" to JsonPrimitive(0)))
        executor.execute("load_workout", mapOf("id" to JsonPrimitive("w1"), "start" to JsonNull))
        executor.execute("load_workout", mapOf("id" to JsonPrimitive("w1"), "start" to JsonPrimitive("true")))
        assertFalse("Non-boolean start must never auto-start belt", treadmillRequests.any { it.first == "/api/program/start" })

        // Omitted start defaults to true
        executor.execute("load_workout", mapOf("id" to JsonPrimitive("w1")))
        assertTrue("Omitted start should default to auto-start", treadmillRequests.any { it.first == "/api/program/start" })
    }

    @Test
    fun `finding 4 - out of range speed and incline are rejected instead of clamped to max`() = runBlocking {
        treadmillServer.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                treadmillRequests += (request.path.orEmpty() to request.body.readUtf8())
                return MockResponse().setResponseCode(200).setBody("{}")
            }
        }

        val executor = TreadmillToolExecutor(api = api)
        val fastRes = executor.execute("set_speed", mapOf("mph" to JsonPrimitive(50.0)))
        val negSpeedRes = executor.execute("set_speed", mapOf("mph" to JsonPrimitive(-1.0)))
        val steepRes = executor.execute("set_incline", mapOf("incline" to JsonPrimitive(90.0)))
        val negIncRes = executor.execute("set_incline", mapOf("incline" to JsonPrimitive(-2.0)))

        assertTrue("Out-of-range speed must not hit treadmill: $treadmillRequests", treadmillRequests.isEmpty())
        assertTrue("fastRes=$fastRes", "range" in fastRes.lowercase())
        assertTrue("negSpeedRes=$negSpeedRes", "range" in negSpeedRes.lowercase())
        assertTrue("steepRes=$steepRes", "range" in steepRes.lowercase())
        assertTrue("negIncRes=$negIncRes", "range" in negIncRes.lowercase())
    }

    @Test
    fun `finding 5 and 7 and 9 - malformed key, auth_tokens key, and http errors never leak secrets or provider names`() = runBlocking {
        val malformedSecret = "AIzaSecret\nWithNewline42"
        val malformedErr = runCatching {
            geminiClient.generateWorkout(malformedSecret, "gemini-2.5-flash", "5 min walk")
        }.exceptionOrNull()
        assertTrue("Malformed key must throw", malformedErr != null)
        assertFalse("Exception must never echo raw key", malformedErr!!.message.orEmpty().contains("AIzaSecret"))
        assertFalse("Exception must not mention Gemini", malformedErr.message.orEmpty().contains("Gemini", ignoreCase = true))

        // Finding #7: auth_tokens/ ephemeral token rejected by DirectGeminiCoach and GeminiDirectClient
        val authTokenErr = runCatching {
            geminiClient.generateWorkout("auth_tokens/live-only", "gemini-2.5-flash", "5 min walk")
        }.exceptionOrNull()
        assertTrue("Live ephemeral token must be rejected by direct REST client", authTokenErr != null)

        val coachWithLiveToken = DirectGeminiCoach(
            geminiClient = geminiClient,
            toolExecutor = TreadmillToolExecutor(api = api),
            apiKeyProvider = { "auth_tokens/live-only" },
            chatModelProvider = { "gemini-2.5-flash" },
            smartassProvider = { false },
            stateContextProvider = { "" },
        )
        assertTrue(coachWithLiveToken.send("hi") is CoachOutcome.Unconfigured)

        // Finding #9: HTTP error message uses neutral copy (no "Gemini")
        geminiServer.enqueue(MockResponse().setResponseCode(503).setBody("unavailable"))
        val httpErr = runCatching {
            geminiClient.generateWorkout("AIzaValidKey123", "gemini-2.5-flash", "5 min walk")
        }.exceptionOrNull()
        assertTrue("HTTP 503 must throw", httpErr != null)
        assertFalse("User-facing error must not name Gemini: ${httpErr!!.message}", httpErr.message.orEmpty().contains("Gemini", ignoreCase = true))
        assertTrue("Should mention HTTP 503: ${httpErr.message}", httpErr.message.orEmpty().contains("503"))
    }

    @Test
    fun `finding 8 - generated interval speed clamps to minimum 0_5 mph matching esp32 and pi`() {
        val program = geminiClient.parseAndClampProgram(
            """{"name":"Recovery","intervals":[{"name":"Rest","duration":60,"speed":0.0,"incline":0.0},{"name":"Sprint","duration":60,"speed":20.0,"incline":25.0}]}"""
        )
        assertEquals(0.5, program.intervals[0].speed, 1e-6)
        assertEquals(12.0, program.intervals[1].speed, 1e-6)
        assertEquals(15.0, program.intervals[1].incline, 1e-6)
    }

    @Test
    fun `start_workout reports failure instead of Started when treadmill returns running=false`() = runBlocking {
        var startedSignals = 0
        treadmillServer.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                return when (request.path) {
                    "/api/program/start" -> MockResponse()
                        .setResponseCode(200)
                        .setBody("""{"ok":false,"error":"No program loaded"}""")
                    else -> MockResponse().setResponseCode(404)
                }
            }
        }

        val executor = TreadmillToolExecutor(
            api = api,
            onWorkoutStarted = { startedSignals++ },
        )
        val res = executor.execute("start_workout", emptyMap())
        assertTrue("Must report failure when running=false, got: $res", res.startsWith("Failed to start workout"))
        assertTrue("Must surface ESP32 error reason, got: $res", "No program loaded" in res)
        assertFalse("Must never falsely claim Started when running=false", res.startsWith("Started"))
        assertEquals("onWorkoutStarted must not fire when start refused", 0, startedSignals)
    }

    @Test
    fun `resume_program and extend_interval surface ESP32 error JSON instead of false success`() = runBlocking {
        var startedSignals = 0
        treadmillServer.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                return when (request.requestUrl?.encodedPath) {
                    "/api/program" -> MockResponse().setResponseCode(200)
                        .setBody("""{"type":"program","running":true,"paused":true,"completed":false,"current_interval":0,"interval_elapsed":10,"total_elapsed":10,"total_duration":300}""")
                    "/api/program/pause", "/api/program/extend" -> MockResponse().setResponseCode(200)
                        .setBody("""{"ok":false,"error":"No program running"}""")
                    else -> MockResponse().setResponseCode(404)
                }
            }
        }
        val executor = TreadmillToolExecutor(
            api = api,
            onWorkoutStarted = { startedSignals++ },
        )
        val resumeRes = executor.execute("resume_program", emptyMap())
        assertTrue("resume_program must fail on ESP32 error JSON: $resumeRes", resumeRes.startsWith("Failed to resume program") && "No program running" in resumeRes)
        assertEquals("onWorkoutStarted must not fire when resume fails", 0, startedSignals)

        val extendRes = executor.execute("extend_interval", mapOf("seconds" to JsonPrimitive(60)))
        assertTrue("extend_interval must fail on ESP32 error JSON: $extendRes", extendRes.startsWith("Failed to adjust interval") && "No program running" in extendRes)
    }

    @Test
    fun `generateWorkout and extractIntent send zero or minimal thinkingConfig only for supported models`() = runBlocking {
        // 1. gemini-2.5-flash -> thinkingBudget = 0 on generateWorkout
        geminiServer.enqueue(
            MockResponse().setResponseCode(200).setBody(
                """{"candidates":[{"content":{"parts":[{"text":"{\"name\":\"Quick Walk\",\"intervals\":[{\"name\":\"Warmup\",\"duration\":60,\"speed\":2.5,\"incline\":0}]}"}]}}]}"""
            )
        )
        geminiClient.generateWorkout("AIzaValidKey123", "gemini-2.5-flash", "quick 1 min walk")
        val req25 = geminiServer.takeRequest()
        val body25 = AppJson.parseToJsonElement(req25.body.readUtf8()).jsonObject
        val think25 = body25["generationConfig"]!!.jsonObject["thinkingConfig"]!!.jsonObject
        assertEquals("0", think25["thinkingBudget"]!!.jsonPrimitive.content)

        // 1b. gemini-2.5-pro -> thinkingBudget = 128
        geminiServer.enqueue(
            MockResponse().setResponseCode(200).setBody(
                """{"candidates":[{"content":{"parts":[{"text":"[]"}]}}]}"""
            )
        )
        geminiClient.extractIntent("AIzaValidKey123", "gemini-2.5-pro", "Setting speed")
        val req25Pro = geminiServer.takeRequest()
        val body25Pro = AppJson.parseToJsonElement(req25Pro.body.readUtf8()).jsonObject
        assertEquals("128", body25Pro["generationConfig"]!!.jsonObject["thinkingConfig"]!!.jsonObject["thinkingBudget"]!!.jsonPrimitive.content)

        // 2. gemini-3-flash-preview (default CHAT_MODEL, Arch C) & gemini-3.5-flash-lite -> thinkingLevel = "minimal"
        assertEquals("gemini-3-flash-preview", com.precor.treadmill.voice.GeminiDefaults.CHAT_MODEL)
        for (flashModel in listOf("gemini-3-flash-preview", "gemini-3.5-flash-lite")) {
            geminiServer.enqueue(
                MockResponse().setResponseCode(200).setBody(
                    """{"candidates":[{"content":{"parts":[{"text":"[]"}]}}]}"""
                )
            )
            geminiClient.extractIntent("AIzaValidKey123", flashModel, "Setting speed to 4")
            val req3Flash = geminiServer.takeRequest()
            val body3Flash = AppJson.parseToJsonElement(req3Flash.body.readUtf8()).jsonObject
            assertEquals(
                "minimal",
                body3Flash["generationConfig"]!!.jsonObject["thinkingConfig"]!!.jsonObject["thinkingLevel"]!!.jsonPrimitive.content,
            )
        }

        // 3. gemini-3-pro-preview, gemini-4-*, and gemini-2.0-flash -> thinkingConfig omitted cleanly (no HTTP 400)
        for (model in listOf("gemini-3-pro-preview", "gemini-4-flash", "gemini-2.0-flash")) {
            geminiServer.enqueue(
                MockResponse().setResponseCode(200).setBody(
                    """{"candidates":[{"content":{"parts":[{"text":"[]"}]}}]}"""
                )
            )
            geminiClient.extractIntent("AIzaValidKey123", model, "Stopping")
            val req = geminiServer.takeRequest()
            val body = AppJson.parseToJsonElement(req.body.readUtf8()).jsonObject
            assertEquals("thinkingConfig must be omitted for $model", null, body["generationConfig"]!!.jsonObject["thinkingConfig"])
        }
    }

    @Test
    fun `generate_workout response is user-safe and pause_program returns typed failure when state unverifiable`() = runBlocking {
        treadmillServer.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                return when (request.path) {
                    "/api/program/load" -> MockResponse().setResponseCode(200).setBody("""{"ok":true}""")
                    "/api/program" -> MockResponse().setResponseCode(500).setBody("internal error")
                    else -> MockResponse().setResponseCode(404)
                }
            }
        }
        val executor = TreadmillToolExecutor(
            api = api,
            workoutGenerator = {
                com.precor.treadmill.data.remote.models.Program(
                    name = "30 Min Intervals",
                    intervals = listOf(
                        com.precor.treadmill.data.remote.models.Interval("Warmup", 300.0, 3.0, 0.0),
                        com.precor.treadmill.data.remote.models.Interval("Run", 1200.0, 6.0, 1.0),
                        com.precor.treadmill.data.remote.models.Interval("Cooldown", 300.0, 2.5, 0.0),
                    ),
                )
            },
        )
        val genRes = executor.executeTyped("generate_workout", mapOf("description" to JsonPrimitive("30 minute interval workout")))
        assertTrue(genRes.succeeded)
        assertTrue("Must indicate loaded and ready: ${genRes.message}", "Loaded and ready to start." in genRes.message)
        assertFalse("Must not force a second confirmation prompt: ${genRes.message}", "Ask the user if they want to start." in genRes.message)
        assertFalse("Must not leak internal tool-call directives into user-visible text: ${genRes.message}", "start_workout" in genRes.message)

        // Pause refusal when /api/program fails must return succeeded=false (never speak false "Paused"!)
        val pauseRes = executor.executeTyped("pause_program", emptyMap())
        assertFalse("Unverifiable program state must return succeeded=false: $pauseRes", pauseRes.succeeded)
        assertTrue("Must explain refusal: ${pauseRes.message}", "Unable to verify" in pauseRes.message)
    }

    @Test
    fun `handlePause rejects TOCTOU toggle that returned paused=false and handleStop trips StopFence`() = runBlocking {
        var stopTrips = 0
        var hardStopCalls = 0
        treadmillServer.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                return when (request.requestUrl?.encodedPath) {
                    "/api/program" -> MockResponse().setResponseCode(200)
                        .setBody("""{"type":"program","running":true,"paused":false,"completed":false,"current_interval":0,"interval_elapsed":10,"total_elapsed":10,"total_duration":300}""")
                    // Simulate TOCTOU race: another surface paused first, so toggle POST resumed (paused=false)!
                    "/api/program/pause" -> MockResponse().setResponseCode(200)
                        .setBody("""{"type":"program","running":true,"paused":false,"completed":false,"current_interval":0,"interval_elapsed":10,"total_elapsed":10,"total_duration":300}""")
                    "/api/program/stop" -> {
                        hardStopCalls++
                        MockResponse().setResponseCode(200).setBody("""{"ok":true}""")
                    }
                    else -> MockResponse().setResponseCode(404)
                }
            }
        }
        val executor = TreadmillToolExecutor(
            api = api,
            onStopTripped = { stopTrips++ },
        )
        val pauseRes = executor.executeTyped("pause_program", emptyMap())
        assertFalse("Toggle returning paused=false must report failure: $pauseRes", pauseRes.succeeded)
        assertEquals("Unconfirmed pause must fail safe to stopProgram()", 1, hardStopCalls)
        assertEquals("handlePause must trip StopFence callback", 1, stopTrips)

        val stopRes = executor.executeTyped("stop_treadmill", emptyMap())
        assertTrue(stopRes.succeeded)
        assertEquals("handleStop must also trip StopFence callback", 2, stopTrips)
    }

    @Test
    fun `close_mic tool executes cleanly even when StopFence is stale`() = runBlocking {
        var closeCount = 0
        val executor = TreadmillToolExecutor(
            api = api,
            onCloseMic = { closeCount++ },
        )
        val res = executor.executeTyped("close_mic", emptyMap(), isStale = { true })
        assertTrue("close_mic must succeed even after StopFence tripped", res.succeeded)
        assertEquals("Microphone closed", res.message)
        assertEquals(1, closeCount)
    }

    @Test
    fun `start_workout with non-empty description refuses cleanly instead of starting stale program when generator is unconfigured`() = runBlocking {
        var startCalls = 0
        val fakeApi = java.lang.reflect.Proxy.newProxyInstance(
            TreadmillApi::class.java.classLoader,
            arrayOf(TreadmillApi::class.java),
        ) { _, method, _ ->
            if (method.name == "startProgram") {
                startCalls++
                com.precor.treadmill.data.remote.models.ProgramMessage(running = true)
            } else {
                null
            }
        } as TreadmillApi

        val executor = TreadmillToolExecutor(api = fakeApi, workoutGenerator = null)
        val res = executor.executeTyped(
            name = "start_workout",
            args = mapOf("description" to JsonPrimitive("20 min hill interval pyramid")),
        )
        assertFalse("Must fail when workoutGenerator is unconfigured for non-steady-state description", res.succeeded)
        assertTrue("Must return generator unconfigured message: ${res.message}", res.message.contains("not configured"))
        assertEquals("Must never fall through and start an old loaded program", 0, startCalls)
    }

    @Test
    fun `resumable stop pauses running program via local state without REST getProgram and fail-safes non-cancellably to stopProgram`() = runBlocking {
        // 1. Running unpaused program + reset omitted -> pauses on STOP_LANE without EVER calling REST getProgram()
        var pauseCalls = 0
        var stopCalls = 0
        var stopTrips = 0
        var pauseShouldSucceed = true
        var pauseShouldThrow = false
        var localRunningUnpaused = true

        val fakeApi = java.lang.reflect.Proxy.newProxyInstance(
            TreadmillApi::class.java.classLoader,
            arrayOf(TreadmillApi::class.java),
        ) { _, method, _ ->
            when (method.name) {
                "getProgram" -> throw AssertionError("handleStop must NEVER await REST_BASE_URL getProgram()")
                "pauseProgram" -> {
                    pauseCalls++
                    if (pauseShouldThrow) throw java.io.IOException("pause failed")
                    com.precor.treadmill.data.remote.models.ProgramMessage(
                        running = true,
                        paused = pauseShouldSucceed,
                    )
                }
                "stopProgram" -> {
                    stopCalls++
                    com.precor.treadmill.data.remote.models.ProgramMessage(running = false, paused = false)
                }
                else -> null
            }
        } as TreadmillApi

        val executor = TreadmillToolExecutor(
            api = fakeApi,
            onStopTripped = { stopTrips++ },
            isProgramRunningUnpaused = { localRunningUnpaused },
        )
        val pausedStop = executor.executeTyped("stop_treadmill", emptyMap())
        assertTrue(pausedStop.succeeded)
        assertTrue("Should confirm resumable pause: ${pausedStop.message}", "resume" in pausedStop.message.lowercase())
        assertEquals(1, stopTrips)
        assertEquals(1, pauseCalls)
        assertEquals(0, stopCalls)

        // 2. Explicit reset=true -> skips pauseProgram and calls stopProgram directly
        val resetStop = executor.executeTyped("stop_treadmill", mapOf("reset" to JsonPrimitive(true)))
        assertTrue(resetStop.succeeded)
        assertEquals(2, stopTrips)
        assertEquals(1, pauseCalls)
        assertEquals(1, stopCalls)

        // 3. Fail-safe: pauseProgram returns paused=false (e.g. concurrent toggle race) -> immediately falls through to stopProgram
        pauseShouldSucceed = false
        val failedPauseStop = executor.executeTyped("stop_treadmill", emptyMap())
        assertTrue(failedPauseStop.succeeded)
        assertEquals(3, stopTrips)
        assertEquals(2, pauseCalls)
        assertEquals(2, stopCalls)

        // 4. Fail-safe: pauseProgram throws -> immediately falls through to stopProgram
        pauseShouldThrow = true
        val thrownPauseStop = executor.executeTyped("stop_treadmill", emptyMap())
        assertTrue(thrownPauseStop.succeeded)
        assertEquals(4, stopTrips)
        assertEquals(3, pauseCalls)
        assertEquals(3, stopCalls)

        // 5. Fail-safe: local state says not running-unpaused -> skips pauseProgram and calls stopProgram directly
        pauseShouldThrow = false
        pauseShouldSucceed = true
        localRunningUnpaused = false
        val idleStop = executor.executeTyped("stop_treadmill", emptyMap())
        assertTrue(idleStop.succeeded)
        assertEquals(5, stopTrips)
        assertEquals(3, pauseCalls)
        assertEquals(4, stopCalls)

        // 6. NonCancellable guarantee: caller job cancellation mid-stop still completes stopProgram fallback
        val stopCompletedAfterCancel = java.util.concurrent.CountDownLatch(1)
        val pauseEntered = java.util.concurrent.CountDownLatch(1)
        val releasePause = java.util.concurrent.CountDownLatch(1)
        val cancelApi = java.lang.reflect.Proxy.newProxyInstance(
            TreadmillApi::class.java.classLoader,
            arrayOf(TreadmillApi::class.java),
        ) { _, method, _ ->
            when (method.name) {
                "pauseProgram" -> {
                    pauseEntered.countDown()
                    releasePause.await(2, java.util.concurrent.TimeUnit.SECONDS)
                    throw java.io.IOException("pause failed mid-cancel")
                }
                "stopProgram" -> {
                    stopCompletedAfterCancel.countDown()
                    com.precor.treadmill.data.remote.models.ProgramMessage(running = false, paused = false)
                }
                else -> null
            }
        } as TreadmillApi
        val cancelExecutor = TreadmillToolExecutor(
            api = cancelApi,
            isProgramRunningUnpaused = { true },
        )
        val job = kotlinx.coroutines.CoroutineScope(kotlinx.coroutines.Dispatchers.IO).launch {
            cancelExecutor.executeTyped("stop_treadmill", emptyMap())
        }
        assertTrue(pauseEntered.await(2, java.util.concurrent.TimeUnit.SECONDS))
        job.cancel()
        releasePause.countDown()
        assertTrue(
            "handleStop fallback stopProgram must execute even if caller coroutine was cancelled",
            stopCompletedAfterCancel.await(2, java.util.concurrent.TimeUnit.SECONDS),
        )

        // Verify strict duration budget in PROGRAM_GENERATION_SYSTEM_PROMPT & reset parameter in VoiceTools
        assertTrue(
            "PROGRAM_GENERATION_SYSTEM_PROMPT must include strict warm-up/cool-down total duration budget",
            GeminiDirectClient.PROGRAM_GENERATION_SYSTEM_PROMPT.contains("INCLUDING warm-up and cool-down"),
        )
        val stopDecl = com.precor.treadmill.voice.TOOL_DECLARATIONS.firstOrNull { it.name == "stop_treadmill" }
        assertTrue(
            "VoiceTools stop_treadmill must declare optional boolean reset parameter",
            stopDecl != null && stopDecl.parameters.properties["reset"]?.type == "BOOLEAN" && stopDecl.parameters.required == null,
        )
    }

    @Test
    fun `paused-stop idempotency preserves paused workout unless reset=true or belt moving`() = runBlocking {
        var pauseCalls = 0
        var stopCalls = 0
        var stopTrips = 0
        var pausedAtRest = true

        val fakeApi = java.lang.reflect.Proxy.newProxyInstance(
            TreadmillApi::class.java.classLoader,
            arrayOf(TreadmillApi::class.java),
        ) { _, method, _ ->
            when (method.name) {
                "pauseProgram" -> {
                    pauseCalls++
                    com.precor.treadmill.data.remote.models.ProgramMessage(running = true, paused = true)
                }
                "stopProgram" -> {
                    stopCalls++
                    com.precor.treadmill.data.remote.models.ProgramMessage(running = false, paused = false)
                }
                else -> error("Unexpected API call: ${method.name}")
            }
        } as TreadmillApi

        val executor = TreadmillToolExecutor(
            api = fakeApi,
            onStopTripped = { stopTrips++ },
            isProgramRunningUnpaused = { false },
            isProgramPausedAtRest = { pausedAtRest },
        )

        // 1. Already paused at rest + !reset -> idempotent response, ZERO stopProgram/pauseProgram calls!
        val idempotent = executor.executeTyped("stop_treadmill", emptyMap())
        assertTrue(idempotent.succeeded)
        assertEquals("Treadmill is already paused — say reset to end the workout", idempotent.message)
        assertEquals(1, stopTrips)
        assertEquals(0, pauseCalls)
        assertEquals(0, stopCalls)

        // 2. Explicit reset=true while paused at rest -> hard stops immediately via api.stopProgram()!
        val hardReset = executor.executeTyped("stop_treadmill", mapOf("reset" to JsonPrimitive(true)))
        assertTrue(hardReset.succeeded)
        assertEquals("Treadmill stopped", hardReset.message)
        assertEquals(2, stopTrips)
        assertEquals(0, pauseCalls)
        assertEquals(1, stopCalls)

        // 3. Belt still moving (pausedAtRest == false) -> falls through to api.stopProgram() unconditionally!
        pausedAtRest = false
        val beltMovingStop = executor.executeTyped("stop_treadmill", emptyMap())
        assertTrue(beltMovingStop.succeeded)
        assertEquals(3, stopTrips)
        assertEquals(2, stopCalls)
    }

    @Test
    fun `formatProgramOverview and read-only get_workout expose top speed, max incline, schedule, and 20-interval cap`() = runBlocking {
        val sampleProg = com.precor.treadmill.data.remote.models.Program(
            name = "Summit Intervals",
            intervals = listOf(
                com.precor.treadmill.data.remote.models.Interval("Warm-up", 300.0, 3.5, 1.0),
                com.precor.treadmill.data.remote.models.Interval("Steep Climb", 600.0, 5.0, 9.5),
                com.precor.treadmill.data.remote.models.Interval("Fast Surge", 300.0, 8.5, 2.0),
                com.precor.treadmill.data.remote.models.Interval("Cool-down", 300.0, 3.0, 0.0),
            ),
        )
        val overview = formatProgramOverview(
            program = sampleProg,
            running = true,
            paused = false,
            currentInterval = 1,
            intervalElapsed = 120.0,
            totalElapsed = 420.0,
        )
        assertTrue("Must include name & duration: $overview", "'Summit Intervals'" in overview && "25:00" in overview)
        assertTrue("Must include top speed & interval: $overview", "Top speed: 8.5 mph in \"Fast Surge\"" in overview)
        assertTrue("Must include max incline & interval: $overview", "Max incline: 9.5% in \"Steep Climb\"" in overview)
        assertTrue("Must include planned miles & climb: $overview", "mi," in overview && "ft climb" in overview)
        assertTrue("Must mark current interval: $overview", "2/4 Steep Climb 5:00-15:00: 5.0 mph @ 9.5% [CURRENT]" in overview)

        // > 20 intervals (dense GPX route) caps inline listing with omitted peak summary
        val gpxIntervals = (1..35).map { i ->
            com.precor.treadmill.data.remote.models.Interval(
                name = "Seg $i",
                duration = 60.0,
                speed = if (i == 18) 9.2 else 5.0,
                incline = if (i == 22) 11.5 else 2.0,
            )
        }
        val gpxOverview = formatProgramOverview(
            com.precor.treadmill.data.remote.models.Program(name = "Big GPX", intervals = gpxIntervals),
            maxInlineIntervals = 20,
        )
        assertTrue("Dense GPX must summarize omitted intervals: $gpxOverview", "15 more intervals omitted" in gpxOverview)
        assertTrue("Dense GPX must surface peak speed from middle: $gpxOverview", "9.2 mph in \"Seg 18\"" in gpxOverview)
        assertTrue("Dense GPX must surface peak incline from middle: $gpxOverview", "11.5% in \"Seg 22\"" in gpxOverview)

        // Read-only get_workout works via liveProgramProvider EVEN when isStale() == true, and handles empty state
        var liveProg: com.precor.treadmill.data.remote.models.ProgramMessage? =
            com.precor.treadmill.data.remote.models.ProgramMessage(
                program = sampleProg,
                running = true,
                paused = true,
                currentInterval = 2,
                intervalElapsed = 30.0,
                totalElapsed = 930.0,
                totalDuration = 1500.0,
            )
        var apiGetProgramCalls = 0
        val fakeApi = java.lang.reflect.Proxy.newProxyInstance(
            TreadmillApi::class.java.classLoader,
            arrayOf(TreadmillApi::class.java),
        ) { _, method, _ ->
            when (method.name) {
                "getProgram" -> {
                    apiGetProgramCalls++
                    com.precor.treadmill.data.remote.models.ProgramMessage(running = false, paused = false, program = null)
                }
                else -> error("Unexpected API call: ${method.name}")
            }
        } as TreadmillApi

        val executor = TreadmillToolExecutor(
            api = fakeApi,
            liveProgramProvider = { liveProg },
        )
        val liveRes = executor.executeTyped("get_workout", emptyMap(), isStale = { true })
        assertTrue("Read-only get_workout must succeed even when stale", liveRes.succeeded)
        assertTrue("Must contain PAUSED status & top speed: ${liveRes.message}", "PAUSED" in liveRes.message && "8.5 mph" in liveRes.message)
        assertEquals("Should read live WS program without hitting REST when available", 0, apiGetProgramCalls)

        liveProg = null
        val emptyRes = executor.executeTyped("get_workout", emptyMap())
        assertTrue(emptyRes.succeeded)
        assertEquals("No workout program is currently running or loaded.", emptyRes.message)
        assertEquals("Should fall back to api.getProgram() when live provider is null", 1, apiGetProgramCalls)

        // Dense GPX running in middle slice surfaces BOTH currentInterval and currentInterval + 1
        val midRunOverview = formatProgramOverview(
            program = com.precor.treadmill.data.remote.models.Program(name = "Big GPX", intervals = gpxIntervals),
            running = true,
            paused = false,
            currentInterval = 17, // Seg 18 (index 17) inside omitted slice [13..28)
            intervalElapsed = 20.0,
            totalElapsed = 1040.0,
            maxInlineIntervals = 20,
        )
        assertTrue("Dense running GPX must include current interval in middle slice: $midRunOverview", "18/35 Seg 18" in midRunOverview && "[CURRENT]" in midRunOverview)
        assertTrue("Dense running GPX must include next interval in middle slice: $midRunOverview", "19/35 Seg 19" in midRunOverview)

        // Non-finite (NaN / Inf) duration, speed, incline must never throw in formatProgramOverview
        val nanProg = com.precor.treadmill.data.remote.models.Program(
            name = "NonFinite Safe",
            intervals = listOf(
                com.precor.treadmill.data.remote.models.Interval("Bad", Double.NaN, Double.POSITIVE_INFINITY, Double.NEGATIVE_INFINITY),
                com.precor.treadmill.data.remote.models.Interval("Good", 120.0, 4.0, 2.0),
            ),
        )
        val nanOverview = formatProgramOverview(nanProg, running = true, intervalElapsed = Double.NaN, totalElapsed = Double.POSITIVE_INFINITY)
        assertTrue("NaN-safe overview must still format valid peak speed: $nanOverview", "Top speed: 4.0 mph in \"Good\"" in nanOverview)
        assertFalse("Overview must not contain NaN/Infinity", "NaN" in nanOverview || "Infinity" in nanOverview)

        // REST failure when live == null must return succeeded = false (never fake 'No workout program')
        val failingApi = java.lang.reflect.Proxy.newProxyInstance(
            TreadmillApi::class.java.classLoader,
            arrayOf(TreadmillApi::class.java),
        ) { _, method, _ ->
            when (method.name) {
                "getProgram" -> throw java.io.IOException("connection refused")
                else -> error("Unexpected API call: ${method.name}")
            }
        } as TreadmillApi
        val failingExecutor = TreadmillToolExecutor(api = failingApi, liveProgramProvider = { null })
        val errRes = failingExecutor.executeTyped("get_workout", emptyMap())
        assertFalse("REST error with null live state must return succeeded = false", errRes.succeeded)
        assertTrue("Error message expected: ${errRes.message}", errRes.message.startsWith("Error executing get_workout"))

        // CancellationException in api.getProgram() must propagate (never swallowed)
        val cancellingApi = java.lang.reflect.Proxy.newProxyInstance(
            TreadmillApi::class.java.classLoader,
            arrayOf(TreadmillApi::class.java),
        ) { _, method, _ ->
            when (method.name) {
                "getProgram" -> throw kotlinx.coroutines.CancellationException("cancelled")
                else -> error("Unexpected API call: ${method.name}")
            }
        } as TreadmillApi
        val cancellingExecutor = TreadmillToolExecutor(api = cancellingApi, liveProgramProvider = { null })
        var cancelledPropagated = false
        try {
            cancellingExecutor.executeTyped("get_workout", emptyMap())
        } catch (_: kotlinx.coroutines.CancellationException) {
            cancelledPropagated = true
        }
        assertTrue("CancellationException must propagate from handleGetWorkout", cancelledPropagated)

        // DirectGeminiCoach.TOOL_DECLARATIONS and GeminiDirectClient.extractIntent include get_workout
        assertTrue(
            "DirectGeminiCoach.TOOL_DECLARATIONS must declare get_workout",
            DirectGeminiCoach.TOOL_DECLARATIONS.toString().contains("\"get_workout\""),
        )
        var capturedExtractPrompt = ""
        geminiServer.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                capturedExtractPrompt = request.body.readUtf8()
                return MockResponse().setResponseCode(200).setBody(
                    """{"candidates":[{"content":{"parts":[{"text":"[{\"name\":\"get_workout\",\"args\":{}}]"}]}}]}""",
                )
            }
        }
        val extracted = geminiClient.extractIntent(
            apiKey = "AIzaSyTestKey1234567890",
            model = "gemini-2.5-flash",
            narration = "Let me check your full workout schedule.",
        )
        assertTrue("extractIntent prompt must list get_workout()", "get_workout()" in capturedExtractPrompt)
        assertEquals(listOf("get_workout"), extracted.map { it.name })
    }

    @Test
    fun `get_status reads liveStatusSummaryProvider in zero ms, falls back cleanly, and routes directly in FunctionBridge`() = runBlocking {
        val unusedApi = java.lang.reflect.Proxy.newProxyInstance(
            TreadmillApi::class.java.classLoader,
            arrayOf(TreadmillApi::class.java),
        ) { _, method, _ -> error("Unexpected API call: ${method.name}") } as TreadmillApi

        // 1. Fast path via liveStatusSummaryProvider (even when isStale() == true after Stop!)
        val fastExec = TreadmillToolExecutor(
            api = unusedApi,
            liveStatusSummaryProvider = { "Speed: 4.5 mph\nIncline: 8.0%\nSession calories: 312 kcal" },
        )
        val fastRes = fastExec.executeTyped("get_status", emptyMap(), isStale = { true })
        assertTrue("get_status must succeed via liveStatusSummaryProvider", fastRes.succeeded)
        assertTrue("Must return live summary: ${fastRes.message}", "4.5 mph" in fastRes.message && "312 kcal" in fastRes.message)

        // 2. Fallback path via liveSpeedInclineProvider + liveProgramProvider + workoutSessionNotes
        val notes = WorkoutSessionNotes()
        notes.recordUserNote("Keep incline steep today")
        val fallbackExec = TreadmillToolExecutor(
            api = unusedApi,
            liveSpeedInclineProvider = { 3.2 to 10.5 },
            liveProgramProvider = {
                com.precor.treadmill.data.remote.models.ProgramMessage(
                    running = true,
                    paused = false,
                    currentInterval = 0,
                    program = com.precor.treadmill.data.remote.models.Program(
                        "Steep Hike",
                        intervals = listOf(com.precor.treadmill.data.remote.models.Interval("Climb", 600.0, 3.2, 10.5)),
                    ),
                )
            },
            workoutSessionNotes = notes,
        )
        val fbRes = fallbackExec.executeTyped("get_status", emptyMap())
        assertTrue("Fallback get_status must succeed", fbRes.succeeded)
        assertTrue("Must include speed/incline: ${fbRes.message}", "3.2 mph" in fbRes.message && "10.5%" in fbRes.message)
        assertTrue("Must include active program: ${fbRes.message}", "Steep Hike" in fbRes.message)
        assertTrue("Must include session notes: ${fbRes.message}", "Keep incline steep today" in fbRes.message)

        // 3. FunctionBridge routes get_status directly to directExecutor even when preferDirect = false
        val bridge = com.precor.treadmill.voice.FunctionBridge(
            api = unusedApi,
            directExecutor = fastExec,
            preferDirect = false,
            stopGenerationProvider = { 99L },
        )
        val bridgeRes = bridge.execute("get_status", emptyMap(), originStopEpoch = 1L)
        assertEquals("get_status", bridgeRes.name)
        assertTrue("FunctionBridge must route get_status directly even with stale stop epoch: ${bridgeRes.response}", "312 kcal" in bridgeRes.response)
    }
}
