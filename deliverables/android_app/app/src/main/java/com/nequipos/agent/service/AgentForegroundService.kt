package com.nequipos.agent.service

import android.Manifest
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.BroadcastReceiver
import android.content.ComponentName
import android.content.Context
import android.content.pm.PackageManager
import android.content.Intent
import android.net.wifi.WifiManager
import android.os.Build
import android.os.IBinder
import android.os.PowerManager
import android.provider.Settings
import androidx.core.app.NotificationCompat
import androidx.core.content.ContextCompat
import com.nequipos.agent.BuildConfig
import com.nequipos.agent.R
import com.nequipos.agent.data.local.AppDatabase
import com.nequipos.agent.data.local.SecureConfigStore
import com.nequipos.agent.data.remote.PosApiClient
import com.nequipos.agent.ui.ConfigActivity
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch

class AgentForegroundService : Service() {

    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private var heartbeatJob: Job? = null
    private var wifiLock: WifiManager.WifiLock? = null

    override fun onCreate() {
        super.onCreate()
        createNotificationChannel()
        startForeground(NOTIFICATION_ID, buildPersistentNotification())
        acquireWifiLockSafely()
        startHeartbeatLoop()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (intent?.action == ACTION_SEND_HEARTBEAT) {
            scope.launch {
                dispatchHeartbeatOnce(applicationContext)
            }
        }
        return START_STICKY
    }

    override fun onDestroy() {
        releaseWifiLockSafely()
        heartbeatJob?.cancel()
        scope.cancel()
        super.onDestroy()
    }

    @Suppress("DEPRECATION")
    private fun acquireWifiLockSafely() {
        try {
            val wm = applicationContext.getSystemService(Context.WIFI_SERVICE) as? WifiManager ?: return
            val mode = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                WifiManager.WIFI_MODE_FULL_LOW_LATENCY
            } else {
                WifiManager.WIFI_MODE_FULL_HIGH_PERF
            }
            val lock = wm.createWifiLock(mode, "NequiPayPOS:WifiKeepAlive").apply {
                setReferenceCounted(false)
            }
            if (!lock.isHeld) {
                lock.acquire()
            }
            wifiLock = lock
        } catch (_: Exception) {
            // Ignora fallas en dispositivos sin hardware Wi-Fi estándar
        }
    }

    private fun releaseWifiLockSafely() {
        try {
            if (wifiLock?.isHeld == true) {
                wifiLock?.release()
            }
        } catch (_: Exception) {
        } finally {
            wifiLock = null
        }
    }

    override fun onBind(intent: Intent?): IBinder? = null

    private fun startHeartbeatLoop() {
        if (heartbeatJob?.isActive == true) return
        heartbeatJob = scope.launch {
            while (isActive) {
                try {
                    dispatchHeartbeatOnce(applicationContext)
                } catch (_: Exception) {
                }
                delay(30_000L)
            }
        }
    }

    private fun createNotificationChannel() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val channel = NotificationChannel(
                CHANNEL_ID,
                getString(R.string.notification_channel_name),
                NotificationManager.IMPORTANCE_LOW
            ).apply {
                description = getString(R.string.notification_channel_desc)
                setShowBadge(false)
            }
            val manager = getSystemService(NotificationManager::class.java)
            manager.createNotificationChannel(channel)
        }
    }

    private fun buildPersistentNotification(): Notification {
        val openIntent = PendingIntent.getActivity(
            this,
            0,
            Intent(this, ConfigActivity::class.java),
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT
        )

        return NotificationCompat.Builder(this, CHANNEL_ID)
            .setContentTitle("NequiPay POS escuchando pagos")
            .setContentText("Sincronización LAN y monitoreo activos en segundo plano")
            .setSmallIcon(R.drawable.ic_notification)
            .setOngoing(true)
            .setPriority(NotificationCompat.PRIORITY_LOW)
            .setContentIntent(openIntent)
            .build()
    }

    companion object {
        private const val CHANNEL_ID = "nequipos_foreground_channel"
        private const val NOTIFICATION_ID = 4091
        private const val ACTION_SEND_HEARTBEAT = "com.nequipos.agent.action.SEND_HEARTBEAT"

        fun ensureRunning(context: Context) {
            val intent = Intent(context, AgentForegroundService::class.java)
            try {
                ContextCompat.startForegroundService(context, intent)
            } catch (_: Exception) {
                // En Android 12+, si se invoca en segundo plano sin exención de batería,
                // se reintentará al abrir ConfigActivity o al recibir evento de notificación.
            }
        }

        fun triggerHeartbeatNow(context: Context) {
            val intent = Intent(context, AgentForegroundService::class.java).apply {
                action = ACTION_SEND_HEARTBEAT
            }
            try {
                ContextCompat.startForegroundService(context, intent)
            } catch (_: Exception) {
                // Fallback si no es posible iniciar servicio en primer plano desde segundo plano
            }
        }

        suspend fun dispatchHeartbeatOnce(context: Context): Boolean {
            val appCtx = context.applicationContext
            val store = SecureConfigStore(appCtx)
            val cfg = store.getServerConfig()
            if (!cfg.isConfigured) return false

            val component = ComponentName(appCtx, NequiNotificationListenerService::class.java).flattenToString()
            val enabledRaw = Settings.Secure.getString(appCtx.contentResolver, "enabled_notification_listeners").orEmpty()
            val listenerEnabled = enabledRaw.split(":").any { it.equals(component, ignoreCase = true) }

            val pm = appCtx.getSystemService(PowerManager::class.java)
            val batteryUnrestricted = pm?.isIgnoringBatteryOptimizations(appCtx.packageName) ?: false

            val pendingCount = try {
                AppDatabase.getInstance(appCtx).pendingDepositDao().countPending()
            } catch (_: Exception) {
                0
            }

            val smsEnabled = store.isSmsCaptureEnabled()
            val smsGranted = ContextCompat.checkSelfPermission(
                appCtx,
                Manifest.permission.RECEIVE_SMS
            ) == PackageManager.PERMISSION_GRANTED

            val model = "${Build.MANUFACTURER} ${Build.MODEL}".trim()
            val wakeLock = try {
                pm?.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "NequiPayPOS:HeartbeatLock")?.apply {
                    setReferenceCounted(false)
                    acquire(10_000L)
                }
            } catch (_: Exception) {
                null
            }
            return try {
                PosApiClient().sendHeartbeat(
                    config = cfg,
                    deviceId = store.getOrCreateDeviceId(),
                    deviceModel = model,
                    appVersion = BuildConfig.VERSION_NAME,
                    listenerEnabled = listenerEnabled,
                    listenerConnected = NequiNotificationListenerService.isConnected,
                    batteryUnrestricted = batteryUnrestricted,
                    pendingQueueCount = pendingCount,
                    lastEventText = store.getLastSyncStatus(),
                    smsCaptureEnabled = smsEnabled,
                    smsPermissionGranted = smsGranted,
                )
            } finally {
                try {
                    if (wakeLock?.isHeld == true) {
                        wakeLock.release()
                    }
                } catch (_: Exception) {
                }
            }
        }
    }
}

class BootCompletedReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent?) {
        if (intent?.action == Intent.ACTION_BOOT_COMPLETED) {
            AgentForegroundService.ensureRunning(context)
        }
    }
}
