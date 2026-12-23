import java.net.URI
import java.util.Properties
import java.security.MessageDigest
import java.io.DataInputStream
import java.util.zip.ZipFile

plugins {
    alias(libs.plugins.android.application)
    alias(libs.plugins.kotlin.android)
    alias(libs.plugins.kotlin.compose)
    alias(libs.plugins.kotlin.serialization)
}

/** The commit that last changed the app, `-dirty` if built from uncommitted edits. Shown in Settings. */
val appBuildId: String = run {
    fun git(vararg args: String): String =
        providers.exec { commandLine("git", *args, "--", rootDir.path) }.standardOutput.asText.get().trim()
    val commit = git("log", "-1", "--format=%H").take(10)
    check(commit.isNotEmpty()) { "the app sources have no Git commit to name the build after" }
    if (git("status", "--porcelain", "--untracked-files=all").isEmpty()) commit else "$commit-dirty"
}

/** The sync server's address, from git-ignored sync.properties. Empty hides households and sends nothing. */
val syncBaseUrl: String = Properties().apply {
    rootProject.file("sync.properties").takeIf { it.isFile }?.inputStream()?.use { load(it) }
}.getProperty("syncBaseUrl", "").trim()

val generatedSttAssetsDir = layout.buildDirectory.dir("generated/sttAssets")

val downloadSttAssets by tasks.registering {
    val sttModelBaseUrl =
        "https://huggingface.co/csukuangfj/sherpa-onnx-streaming-zipformer-en-20M-2023-02-17/resolve/main"
    val pinnedFiles = mapOf(
        "encoder-epoch-99-avg-1.int8.onnx" to "3810755ce7c3ab26b42a8bcf39d191308fa27fb0f53358823ba46141d03b7eb3",
        "decoder-epoch-99-avg-1.int8.onnx" to "21e2a2acd961b3ac72f55be2f10f1a285e1b0b0ba010d7c0b6eab141411b163c",
        "joiner-epoch-99-avg-1.int8.onnx" to "e085d73b593cf9b0707f370dbd656d58327d3fe36d80d849202ef81df02cb01e",
        "tokens.txt" to "49e3c2646595fd907228b3c6787069658f67b17377c60aeb8619c4551b2316fb",
    )
    val outputDir = generatedSttAssetsDir.map { it.dir("stt") }
    outputs.dir(generatedSttAssetsDir)

    doLast {
        fun sha256Hex(file: File): String {
            val digest = MessageDigest.getInstance("SHA-256")
            file.inputStream().use { input ->
                val buf = ByteArray(64 * 1024)
                while (true) {
                    val n = input.read(buf)
                    if (n <= 0) break
                    digest.update(buf, 0, n)
                }
            }
            return digest.digest().joinToString("") { "%02x".format(it) }
        }

        val cacheDir = File(
            System.getProperty("user.home"),
            ".cache/precor-treadmill/stt/streaming-zipformer-en-20M-2023-02-17",
        )
        cacheDir.mkdirs()
        val targetDir = outputDir.get().asFile
        targetDir.mkdirs()

        for ((name, expectedSha) in pinnedFiles) {
            val cached = File(cacheDir, name)
            if (!cached.isFile || sha256Hex(cached) != expectedSha) {
                val tmp = File.createTempFile("stt-dl-", ".tmp", cacheDir)
                try {
                    URI("$sttModelBaseUrl/$name").toURL().openStream().use { input ->
                        tmp.outputStream().use { output -> input.copyTo(output) }
                    }
                    val actualSha = sha256Hex(tmp)
                    if (actualSha != expectedSha) {
                        error("SHA-256 mismatch for STT asset $name: expected $expectedSha, got $actualSha")
                    }
                    if (!tmp.renameTo(cached)) {
                        tmp.copyTo(cached, overwrite = true)
                    }
                } finally {
                    if (tmp.exists()) tmp.delete()
                }
            }
            val dest = File(targetDir, name)
            if (!dest.isFile || sha256Hex(dest) != expectedSha) {
                cached.copyTo(dest, overwrite = true)
            }
        }
    }
}

android {
    namespace = "com.precor.treadmill"
    compileSdk = 35

    defaultConfig {
        applicationId = "com.precor.treadmill"
        minSdk = 28
        targetSdk = 35
        versionCode = 1
        versionName = "1.0 ($appBuildId)"
        buildConfigField("String", "SYNC_BASE_URL", "\"$syncBaseUrl\"")

        testInstrumentationRunner = "androidx.test.runner.AndroidJUnitRunner"

        ndk {
            // Restrict to ABIs where sherpa-onnx-static-link-onnxruntime statically links
            // ONNX Runtime (avoids x86 dynamic libonnxruntime.so ABI mismatch with ORT 1.18.0).
            abiFilters += listOf("arm64-v8a", "armeabi-v7a", "x86_64")
        }
    }

    testBuildType = "uiTest"

    signingConfigs {
        getByName("debug") {
            // Disable v3/v4 signing to shrink debug APK (~10MB vs ~62MB)
            enableV3Signing = false
            enableV4Signing = false
        }
    }

    buildTypes {
        debug {
            isMinifyEnabled = true
            proguardFiles(
                getDefaultProguardFile("proguard-android-optimize.txt"),
                "proguard-rules.pro"
            )
        }
        create("uiTest") {
            initWith(getByName("debug"))
            // Its own identity, so the emulator runner can tell it from a real-capable build.
            applicationIdSuffix = ".uitest"
            isMinifyEnabled = false
            // Always a server on the device or behind `adb reverse`, never a real one.
            buildConfigField("String", "SYNC_BASE_URL", "\"http://localhost:8791\"")
            matchingFallbacks += listOf("debug")
        }
        release {
            isMinifyEnabled = true
            proguardFiles(
                getDefaultProguardFile("proguard-android-optimize.txt"),
                "proguard-rules.pro"
            )
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    kotlinOptions {
        jvmTarget = "17"
    }

    buildFeatures {
        compose = true
        buildConfig = true
    }

    sourceSets {
        getByName("main") {
            assets.srcDir(generatedSttAssetsDir)
        }
        // The real BLE and Pi-bridge ports are bound only in builds that may reach a treadmill.
        // uiTest binds a fake board from src/uiTest instead (see verifyNoFakeBoard below).
        getByName("debug") { java.srcDir("src/realBoard/java") }
        getByName("release") { java.srcDir("src/realBoard/java") }
    }

    packaging {
        jniLibs {
            // sherpa-onnx-static-link-onnxruntime statically links ONNX Runtime on arm64-v8a/
            // armeabi-v7a/x86_64 and only includes libonnxruntime.so on x86.
            pickFirsts += "**/libonnxruntime.so"
        }
    }
}

tasks.named("preBuild").configure {
    dependsOn(downloadSttAssets)
}

/**
 * Keeps the uiTest fake board out of every build that may reach a real treadmill, by structure
 * rather than by name. It reads each compiled class file's header (name, superclass, interfaces):
 *
 * - debug/release: every class that implements GattPort, directly or through a superclass, must
 *   be one of [REAL_GATT_PORTS], and no class may live in the uiTest-only package
 *   [FAKE_BOARD_PACKAGE]. A renamed or moved copy of the fake is still a GattPort, so it fails.
 * - uiTest: a GattPort implementation must exist in [FAKE_BOARD_PACKAGE]. This proves the scan
 *   sees the fake's code, not just some string that names it.
 */
abstract class VerifyFakeBoardTask : DefaultTask() {
    companion object {
        const val GATT_PORT = "com/precor/treadmill/ble/GattPort"
        const val FAKE_BOARD_PACKAGE = "com/precor/treadmill/fakeboard/"
        val REAL_GATT_PORTS = setOf(
            "com/precor/treadmill/ble/AndroidBleGattPort",
            "com/precor/treadmill/ble/BridgeGattPort",
            "com/precor/treadmill/ble/SmartGattPort",
        )
    }

    @get:InputFiles
    @get:PathSensitive(PathSensitivity.RELATIVE)
    abstract val allJars: ListProperty<RegularFile>

    @get:InputFiles
    @get:PathSensitive(PathSensitivity.RELATIVE)
    abstract val allDirectories: ListProperty<Directory>

    @get:Input
    abstract val expectFakeBoard: Property<Boolean>

    @get:OutputFile
    abstract val report: RegularFileProperty

    private class Header(val name: String, val superName: String?, val interfaces: List<String>)

    /** The class file's own name, superclass and interfaces (JVMS 4.1); null if it is not a class file. */
    private fun header(bytes: ByteArray): Header? {
        val input = DataInputStream(bytes.inputStream())
        if (input.readInt() != 0xCAFEBABE.toInt()) return null
        input.readUnsignedShort(); input.readUnsignedShort() // minor, major
        val count = input.readUnsignedShort()
        val utf8 = arrayOfNulls<String>(count)
        val classIndex = IntArray(count)
        var i = 1
        while (i < count) {
            when (val tag = input.readUnsignedByte()) {
                1 -> utf8[i] = input.readUTF()
                7 -> classIndex[i] = input.readUnsignedShort()
                8, 16, 19, 20 -> input.skipBytes(2)
                15 -> input.skipBytes(3)
                3, 4, 9, 10, 11, 12, 17, 18 -> input.skipBytes(4)
                5, 6 -> { input.skipBytes(8); i++ }
                else -> throw GradleException("unknown constant pool tag $tag")
            }
            i++
        }
        fun className(index: Int): String? = if (index == 0) null else utf8[classIndex[index]]
        input.readUnsignedShort() // access flags
        val name = className(input.readUnsignedShort()) ?: return null
        val superName = className(input.readUnsignedShort())
        val interfaces = List(input.readUnsignedShort()) { className(input.readUnsignedShort())!! }
        return Header(name, superName, interfaces)
    }

    @TaskAction
    fun verify() {
        val headers = mutableMapOf<String, Header>()
        fun add(bytes: ByteArray) { header(bytes)?.let { headers[it.name] = it } }
        for (dir in allDirectories.get()) {
            dir.asFile.walkTopDown().filter { it.isFile && it.name.endsWith(".class") }.forEach { add(it.readBytes()) }
        }
        for (jar in allJars.get()) {
            ZipFile(jar.asFile).use { zip ->
                for (entry in zip.entries()) {
                    if (!entry.isDirectory && entry.name.endsWith(".class")) add(zip.getInputStream(entry).use { it.readBytes() })
                }
            }
        }
        if (headers.isEmpty()) throw GradleException("$name: no classes to scan")

        // Interfaces extending GattPort count too; classes outside the project (libraries) never do.
        val memo = mutableMapOf<String, Boolean>()
        fun isGattPort(type: String?): Boolean {
            if (type == null) return false
            if (type == GATT_PORT) return true
            memo[type]?.let { return it }
            memo[type] = false
            val h = headers[type] ?: return false
            return (isGattPort(h.superName) || h.interfaces.any { isGattPort(it) }).also { memo[type] = it }
        }
        val ports = headers.keys.filter { it != GATT_PORT && isGattPort(it) }.sorted()
        val inFakePackage = headers.keys.filter { it.startsWith(FAKE_BOARD_PACKAGE) }.sorted()
        val fakePorts = ports.filter { it.startsWith(FAKE_BOARD_PACKAGE) }
        val unknownPorts = ports.filter { it !in REAL_GATT_PORTS && !it.startsWith(FAKE_BOARD_PACKAGE) }

        val problems = mutableListOf<String>()
        if (expectFakeBoard.get()) {
            if (fakePorts.isEmpty()) problems += "no GattPort implementation in $FAKE_BOARD_PACKAGE: the fake board is missing"
            if (unknownPorts.isNotEmpty()) problems += "GattPort implementations outside the allowlist and the fake package: $unknownPorts"
        } else {
            if (inFakePackage.isNotEmpty()) problems += "classes from the uiTest-only package $FAKE_BOARD_PACKAGE: $inFakePackage"
            if (unknownPorts.isNotEmpty()) problems += "GattPort implementations that are not the real ports $REAL_GATT_PORTS: $unknownPorts"
        }
        if (problems.isNotEmpty()) throw GradleException("$name: " + problems.joinToString("\n"))
        val summary = "scanned=${headers.size} gattPorts=$ports fakePackageClasses=${inFakePackage.size}"
        report.get().asFile.writeText(summary + "\n")
        logger.lifecycle("$name: $summary")
    }
}

androidComponents {
    onVariants { variant ->
        val cap = variant.name.replaceFirstChar { it.uppercase() }
        val verify = tasks.register<VerifyFakeBoardTask>("verifyFakeBoard$cap") {
            group = "verification"
            description = "Checks the uiTest fake board is ${if (variant.buildType == "uiTest") "in" else "absent from"} the ${variant.name} classes."
            expectFakeBoard.set(variant.buildType == "uiTest")
            report.set(layout.buildDirectory.file("reports/verifyFakeBoard/${variant.name}.txt"))
        }
        variant.artifacts.forScope(com.android.build.api.variant.ScopedArtifacts.Scope.PROJECT)
            .use(verify)
            .toGet(
                com.android.build.api.artifact.ScopedArtifact.CLASSES,
                VerifyFakeBoardTask::allJars,
                VerifyFakeBoardTask::allDirectories,
            )
        tasks.matching { it.name == "assemble$cap" || it.name == "check" }.configureEach { dependsOn(verify) }
    }
}

val trainVoiceModelsWithTheta by tasks.registering(Exec::class) {
    group = "voice"
    description = "Rebuilds on-device ONNX voice models via Theta-3B (pass -PvoiceFromScratch=true for full cold rebuild)"
    workingDir = rootProject.projectDir.parentFile
    val target = if (project.findProperty("voiceFromScratch") == "true") {
        "voice-rebuild-all"
    } else {
        "voice-train-theta"
    }
    commandLine("make", target)
}

dependencies {
    // Compose
    val composeBom = platform(libs.compose.bom)
    implementation(composeBom)
    implementation(libs.compose.ui)
    implementation(libs.compose.ui.graphics)
    implementation(libs.compose.material3)
    implementation(libs.compose.animation)
    implementation(libs.compose.material.icons.extended)
    debugImplementation(libs.compose.ui.tooling)

    // Navigation
    implementation(libs.navigation.compose)

    // Lifecycle
    implementation(libs.lifecycle.runtime.compose)

    // Activity
    implementation(libs.activity.compose)

    // Core
    implementation(libs.core.ktx)

    // Networking
    implementation(libs.okhttp)

    // Serialization
    implementation(libs.kotlinx.serialization.json)

    // Koin DI
    implementation(libs.koin.core)
    implementation(libs.koin.android)
    implementation(libs.koin.compose)

    // DataStore
    implementation(libs.datastore.preferences)

    // Native on-device ONNX Runtime for wake-word, Silero VAD, and System 1 intent router.
    implementation("com.microsoft.onnxruntime:onnxruntime-android:1.18.0")

    // On-device streaming English STT (Apache-2.0, statically linked ONNX Runtime on ARM/x86_64).
    implementation("com.k2fsa.sherpa:sherpa-onnx-static-link-onnxruntime:2.0.3@aar")

    // Testing
    testImplementation(libs.junit)
    testImplementation(libs.okhttp.mockwebserver)
    testImplementation("org.json:json:20240303")
    androidTestImplementation(composeBom)
    androidTestImplementation(libs.compose.ui.test)
    androidTestImplementation(libs.okhttp.mockwebserver)
    debugImplementation(libs.compose.ui.test.manifest)
    add("uiTestImplementation", libs.compose.ui.test.manifest)
}
