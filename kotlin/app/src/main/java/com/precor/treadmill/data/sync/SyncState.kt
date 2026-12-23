package com.precor.treadmill.data.sync

import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import com.precor.treadmill.data.local.ReadResult
import com.precor.treadmill.data.local.StoreFiles
import com.precor.treadmill.di.AppJson
import java.io.File
import java.security.KeyStore
import java.util.Base64
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec
import kotlinx.serialization.Serializable

/** Encrypts the treadmill's key; [open] is null for bytes it can't read. */
interface KeyBox {
    fun seal(b: ByteArray): ByteArray
    fun open(b: ByteArray): ByteArray?
}

/** AES-GCM with a key that never leaves the Android Keystore. */
class KeystoreKeyBox : KeyBox {
    private val alias = "treddy.sync"
    private val ivBytes = 12

    private fun secret(): SecretKey {
        val store = KeyStore.getInstance("AndroidKeyStore").apply { load(null) }
        (store.getKey(alias, null) as SecretKey?)?.let { return it }
        return KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, "AndroidKeyStore").apply {
            init(
                KeyGenParameterSpec.Builder(alias, KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT)
                    .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                    .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
                    .setKeySize(256)
                    .build(),
            )
        }.generateKey()
    }

    private fun cipher() = Cipher.getInstance("AES/GCM/NoPadding")

    override fun seal(b: ByteArray): ByteArray {
        val cipher = cipher().apply { init(Cipher.ENCRYPT_MODE, secret()) }
        return cipher.iv + cipher.doFinal(b)
    }

    override fun open(b: ByteArray): ByteArray? = runCatching {
        val cipher = cipher().apply { init(Cipher.DECRYPT_MODE, secret(), GCMParameterSpec(128, b, 0, ivBytes)) }
        cipher.doFinal(b, ivBytes, b.size - ivBytes)
    }.getOrNull()
}

/** A QR code on the screen, waiting for a phone. [linking] is for a person, else for the treadmill. */
@Serializable
data class PendingPairing(
    val id: String = "",
    val code: String = "",
    val url: String = "",
    val qr: List<String> = emptyList(),
    val expiresAt: Long = 0,
    val pollEvery: Long = 3,
    val linking: Boolean = false,
)

/** `files/sync/sync.json`. [sent] holds the ids the server said it saved, per tablet person. */
@Serializable
data class SyncDoc(
    val household: String = "",
    val treadmill: String = "",
    val removed: Boolean = false,
    /** The treadmill's key, sealed and in base64. During a first pairing it isn't approved yet. */
    val key: String = "",
    val pairing: PendingPairing? = null,
    val sent: Map<String, Set<String>> = emptyMap(),
)

class SyncState(filesDir: File, private val box: KeyBox) {
    private val files = StoreFiles(AppJson)
    private val file = File(filesDir, "sync/sync.json")

    var doc = SyncDoc()
        private set

    fun load() {
        doc = when (val read = files.read<SyncDoc>(file)) {
            is ReadResult.Ok -> read.value
            ReadResult.Missing -> SyncDoc()
            ReadResult.Corrupt -> SyncDoc().also {
                file.renameTo(File(file.path + ".unreadable-" + System.currentTimeMillis()))
            }
        }
    }

    /** Throws if it can't be written; memory keeps [next] all the same. */
    fun save(next: SyncDoc) {
        if (next == doc) return
        doc = next
        files.write(file, next)
    }

    /** Starts over in memory only: a key the Keystore can't read today may be readable tomorrow. */
    fun forget() {
        doc = SyncDoc()
    }

    fun seal(key: String): String = Base64.getEncoder().encodeToString(box.seal(key.toByteArray()))

    /** Null if there is no key, or it can't be read any more. */
    fun key(): String? = doc.key.takeIf { it.isNotEmpty() }
        ?.let { runCatching { box.open(Base64.getDecoder().decode(it))?.decodeToString() }.getOrNull() }
}
