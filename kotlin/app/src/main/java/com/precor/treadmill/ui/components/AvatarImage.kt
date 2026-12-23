package com.precor.treadmill.ui.components

import android.graphics.Bitmap
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.ImageDecoder
import java.io.ByteArrayOutputStream
import java.io.IOException
import kotlin.math.max

private const val AVATAR_MAX_PX = 512
private const val AVATAR_JPEG_QUALITY = 85

/**
 * [source] as a small upright JPEG with nothing in it but the picture: no camera details, no place.
 * Throws [IOException] if it isn't an image.
 */
fun shrinkAvatar(source: ImageDecoder.Source): ByteArray =
    ImageDecoder.decodeBitmap(source) { decoder, info, _ ->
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

/** Drawn on white first: JPEG has no transparency, and refuses some kinds of bitmap. */
fun Bitmap.toAvatarJpeg(): ByteArray {
    val opaque = Bitmap.createBitmap(width, height, Bitmap.Config.ARGB_8888)
    Canvas(opaque).apply { drawColor(Color.WHITE) }.drawBitmap(this, 0f, 0f, null)
    return ByteArrayOutputStream().also {
        if (!opaque.compress(Bitmap.CompressFormat.JPEG, AVATAR_JPEG_QUALITY, it)) throw IOException("couldn't save the photo")
    }.toByteArray()
}
