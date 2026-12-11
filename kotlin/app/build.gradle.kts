import java.net.URI
import java.security.MessageDigest

plugins {
    alias(libs.plugins.android.application)
    alias(libs.plugins.kotlin.android)
    alias(libs.plugins.kotlin.compose)
    alias(libs.plugins.kotlin.serialization)
}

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
        versionName = "1.0"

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
            isMinifyEnabled = false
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
    }

    sourceSets {
        getByName("main") {
            assets.srcDir(generatedSttAssetsDir)
        }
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
    implementation(libs.compose.ui.tooling.preview)
    implementation(libs.compose.material3)
    implementation(libs.compose.material3.window)
    implementation(libs.compose.animation)
    implementation(libs.compose.material.icons.extended)
    debugImplementation(libs.compose.ui.tooling)

    // Navigation
    implementation(libs.navigation.compose)

    // Lifecycle
    implementation(libs.lifecycle.runtime.compose)
    implementation(libs.lifecycle.viewmodel.compose)

    // Activity
    implementation(libs.activity.compose)

    // Core
    implementation(libs.core.ktx)

    // Networking
    implementation(libs.okhttp)
    implementation(libs.retrofit)
    implementation(libs.retrofit.serialization)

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
    testImplementation(libs.okhttp.tls)
    testImplementation("org.json:json:20240303")
    androidTestImplementation(composeBom)
    androidTestImplementation(libs.compose.ui.test)
    debugImplementation(libs.compose.ui.test.manifest)
    add("uiTestImplementation", libs.compose.ui.test.manifest)
}
