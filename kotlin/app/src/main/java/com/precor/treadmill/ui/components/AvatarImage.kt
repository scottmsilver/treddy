package com.precor.treadmill.ui.components

import android.graphics.Bitmap
import android.graphics.ImageDecoder
import java.io.ByteArrayOutputStream
import java.io.IOException
import java.nio.ByteBuffer
import kotlin.math.max

private const val AVATAR_MAX_PX = 512
private const val AVATAR_JPEG_QUALITY = 85

/**
 * [bytes] as a small upright JPEG with nothing in it but the picture: no camera details, no place.
 * Throws [IOException] if it isn't an image.
 */
fun shrinkAvatar(bytes: ByteArray): ByteArray =
    ImageDecoder.decodeBitmap(ImageDecoder.createSource(ByteBuffer.wrap(bytes))) { decoder, info, _ ->
        // Decoded at the final size, so a huge photo never fills memory.
        val longest = max(info.size.width, info.size.height)
        if (longest > AVATAR_MAX_PX) {
            val scale = AVATAR_MAX_PX.toDouble() / longest
            decoder.setTargetSize(
                (info.size.width * scale).toInt().coerceAtLeast(1),
                (info.size.height * scale).toInt().coerceAtLeast(1),
            )
        }
        decoder.allocator = ImageDecoder.ALLOCATOR_SOFTWARE
    }.toAvatarJpeg()

fun Bitmap.toAvatarJpeg(): ByteArray =
    ByteArrayOutputStream().also { compress(Bitmap.CompressFormat.JPEG, AVATAR_JPEG_QUALITY, it) }.toByteArray()
