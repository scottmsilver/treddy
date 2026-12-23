package com.precor.treadmill.ui.components

import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.graphics.Color
import android.graphics.ImageDecoder
import android.media.ExifInterface
import androidx.test.ext.junit.runners.AndroidJUnit4
import java.io.ByteArrayInputStream
import java.io.ByteArrayOutputStream
import java.io.File
import java.io.IOException
import java.nio.ByteBuffer
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith

@RunWith(AndroidJUnit4::class)
class AvatarImageTest {
    private fun shrinkAvatar(bytes: ByteArray) = shrinkAvatar(ImageDecoder.createSource(ByteBuffer.wrap(bytes)))

    /** Left half red, right half blue. */
    private fun photo(w: Int, h: Int, edit: ExifInterface.() -> Unit = {}): ByteArray {
        val bitmap = Bitmap.createBitmap(w, h, Bitmap.Config.ARGB_8888).apply {
            eraseColor(Color.BLUE)
            setPixels(IntArray(w / 2 * h) { Color.RED }, 0, w / 2, 0, 0, w / 2, h)
        }
        val file = File.createTempFile("photo", ".jpg")
        file.outputStream().use { bitmap.compress(Bitmap.CompressFormat.JPEG, 95, it) }
        ExifInterface(file.path).apply { edit(); saveAttributes() }
        return file.readBytes().also { file.delete() }
    }

    private fun decode(bytes: ByteArray) = BitmapFactory.decodeByteArray(bytes, 0, bytes.size)!!

    @Test fun aLargePhotoIsShrunk() {
        val small = decode(shrinkAvatar(photo(3000, 2000)))
        assertEquals(512 to 341, small.width to small.height)
    }

    @Test fun aSidewaysPhoneShotIsUpright() {
        val turned = photo(1200, 600) {
            setAttribute(ExifInterface.TAG_ORIENTATION, ExifInterface.ORIENTATION_ROTATE_90.toString())
        }
        val upright = decode(shrinkAvatar(turned))
        assertEquals(256 to 512, upright.width to upright.height)
        assertTrue("red is now on top", Color.red(upright.getPixel(128, 100)) > 200)
        assertTrue("blue is now below", Color.blue(upright.getPixel(128, 400)) > 200)
    }

    @Test fun locationIsRemoved() {
        val tagged = photo(100, 100) {
            setAttribute(ExifInterface.TAG_GPS_LATITUDE, "10/1,0/1,0/1")
            setAttribute(ExifInterface.TAG_GPS_LATITUDE_REF, "N")
        }
        fun latitude(b: ByteArray) = ExifInterface(ByteArrayInputStream(b)).getAttribute(ExifInterface.TAG_GPS_LATITUDE)
        assertTrue(latitude(tagged) != null)
        assertNull(latitude(shrinkAvatar(tagged)))
    }

    @Test fun aSmallOneIsNotEnlarged() {
        val small = decode(shrinkAvatar(photo(100, 60)))
        assertEquals(100 to 60, small.width to small.height)
    }

    @Test fun aTextFileIsRefused() {
        assertThrows(IOException::class.java) { shrinkAvatar("not a photo".toByteArray()) }
        assertThrows(IOException::class.java) { shrinkAvatar(ByteArray(0)) }
    }

    private fun png(config: Bitmap.Config, color: Int): ByteArray = ByteArrayOutputStream().also {
        Bitmap.createBitmap(80, 80, config).apply { eraseColor(color) }.compress(Bitmap.CompressFormat.PNG, 100, it)
    }.toByteArray()

    @Test fun seeThroughPartsAreWhiteNotBlack() {
        val out = decode(shrinkAvatar(png(Bitmap.Config.ARGB_8888, Color.TRANSPARENT)))
        assertEquals(Color.WHITE, out.getPixel(40, 40))
    }

    /** A JPEG can't be made straight from every kind of bitmap; it must never come out empty. */
    @Test fun aBitmapJpegCannotHoldIsConverted() {
        val mask = Bitmap.createBitmap(80, 80, Bitmap.Config.ALPHA_8)
        assertEquals(80, decode(mask.toAvatarJpeg()).width)
    }
}
