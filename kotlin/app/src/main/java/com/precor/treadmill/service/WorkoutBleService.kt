package com.precor.treadmill.service

import android.Manifest
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.content.pm.ServiceInfo
import android.os.Build
import android.os.IBinder
import android.util.Log
import androidx.core.app.NotificationCompat
import androidx.core.content.ContextCompat
import com.precor.treadmill.MainActivity
import com.precor.treadmill.ble.BleTreadmillEngine
import org.koin.android.ext.android.inject

/**
 * `connectedDevice` Foreground Service active ONLY while a workout or belt motion is active
 * (`running || paused || emuSpeed > 0`).
 *
 * Keeps the BLE link + 1 Hz `HEARTBEAT` alive across screen-dim and split-screen transitions
 * so Android's background process throttling never trips Board 1's 4.0 s `AppDeadman`.
 */
class WorkoutBleService : Service() {

    companion object {
        private const val TAG = "WorkoutBleService"
        private const val CHANNEL_ID = "treddy_active_workout_ble"
        private const val NOTIFICATION_ID = 4101
        const val ACTION_START = "com.precor.treadmill.service.START_WORKOUT_BLE"
        const val ACTION_STOP = "com.precor.treadmill.service.STOP_WORKOUT_BLE"

        fun start(context: Context) {
            if (!canStartConnectedDeviceFgs(context)) {
                Log.w(TAG, "Skipping WorkoutBleService start: BLUETOOTH_CONNECT not granted")
                return
            }
            val intent = Intent(context, WorkoutBleService::class.java).setAction(ACTION_START)
            runCatching {
                ContextCompat.startForegroundService(context, intent)
            }.onFailure { t ->
                Log.w(TAG, "Unable to start WorkoutBleService", t)
            }
        }

        fun stop(context: Context) {
            val intent = Intent(context, WorkoutBleService::class.java).setAction(ACTION_STOP)
            runCatching {
                context.stopService(intent)
            }
        }

        fun canStartConnectedDeviceFgs(context: Context): Boolean {
            return if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
                ContextCompat.checkSelfPermission(context, Manifest.permission.BLUETOOTH_CONNECT) ==
                    PackageManager.PERMISSION_GRANTED
            } else {
                true
            }
        }
    }

    private val bleEngine: BleTreadmillEngine by inject()

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (intent?.action == ACTION_STOP) {
            stopForeground(STOP_FOREGROUND_REMOVE)
            stopSelf()
            return START_NOT_STICKY
        }

        if (!canStartConnectedDeviceFgs(this)) {
            Log.w(TAG, "Stopping WorkoutBleService: missing BLUETOOTH_CONNECT permission")
            stopSelf()
            return START_NOT_STICKY
        }

        ensureNotificationChannel()
        val notification = buildNotification()
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                startForeground(
                    NOTIFICATION_ID,
                    notification,
                    ServiceInfo.FOREGROUND_SERVICE_TYPE_CONNECTED_DEVICE,
                )
            } else {
                startForeground(NOTIFICATION_ID, notification)
            }
        } catch (t: Throwable) {
            Log.e(TAG, "startForeground(connectedDevice) failed", t)
            stopSelf()
            return START_NOT_STICKY
        }

        // Ensure BLE engine stays connected while active workout FGS is running
        bleEngine.connect()
        return START_STICKY
    }

    private fun ensureNotificationChannel() {
        val mgr = getSystemService(Context.NOTIFICATION_SERVICE) as? NotificationManager ?: return
        if (mgr.getNotificationChannel(CHANNEL_ID) != null) return
        val channel = NotificationChannel(
            CHANNEL_ID,
            "Active Treadmill Workout",
            NotificationManager.IMPORTANCE_LOW,
        ).apply {
            description = "Keeps Bluetooth treadmill connection active during workouts"
            setShowBadge(false)
        }
        mgr.createNotificationChannel(channel)
    }

    private fun buildNotification(): Notification {
        val launchIntent = Intent(this, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP
        }
        val pi = PendingIntent.getActivity(
            this,
            0,
            launchIntent,
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT,
        )
        return NotificationCompat.Builder(this, CHANNEL_ID)
            .setContentTitle("Treddy Workout Active")
            .setContentText("Bluetooth treadmill connection active")
            .setSmallIcon(android.R.drawable.stat_sys_data_bluetooth)
            .setOngoing(true)
            .setContentIntent(pi)
            .build()
    }
}
