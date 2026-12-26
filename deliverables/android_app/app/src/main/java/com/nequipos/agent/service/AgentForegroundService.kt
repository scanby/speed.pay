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
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.PackageManager
import android.net.ConnectivityManager
import android.net.Network
import android.net.wifi.WifiManager
import android.os.Build
import android.os.IBinder
import android.os.PowerManager
import android.provider.Settings
import androidx.core.app.NotificationCompat
import androidx.core.app.NotificationManagerCompat
import androidx.core.content.ContextCompat
import com.nequipos.agent.BuildConfig
import com.nequipos.agent.R
import com.nequipos.agent.audio.PhoneVoiceAnnouncer
import com.nequipos.agent.data.local.AppDatabase
import com.nequipos.agent.data.local.SecureConfigStore
import com.nequipos.agent.data.remote.PosApiClient
import com.nequipos.agent.power.ForegroundStatusText
import com.nequipos.agent.power.NequiHealthMonitor
import com.nequipos.agent.power.NequiHealthStatus
import com.nequipos.agent.power.isPluggedIn
import com.nequipos.agent.ui.ConfigActivity
import com.nequipos.agent.worker.SyncDepositsWorker
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import java.time.Instant

class AgentForegroundService : Service() {

    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private var heartbeatJob: Job? = null
    private var wifiLock: WifiManager.WifiLock? = null
    private var chargingWakeLock: PowerManager.WakeLock? = null
    private var powerReceiver: BroadcastReceiver? = null
    private var networkCallback: ConnectivityManager.NetworkCallback? = null

    override fun onCreate() {
        super.onCreate()
        createNotificationChannel()
        startForeground(NOTIFICATION_ID, buildPersistentNotification(this, currentStatusText(this, 0)))
        isRunning = true
        registerPowerReceiver()
        applyPowerLocks(isPluggedIn(this))
        registerNetworkCallback()
        PowerWatchdogReceiver.schedule(this)
        try {
            SyncDepositsWorker.enqueuePeriodicSafetyNet(this)
        } catch (_: Exception) {
        }
        startHeartbeatLoop()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (intent?.action == ACTION_REFRESH_POWER_LOCKS) {
            applyPowerLocks(isPluggedIn(this))
        }
        val sendHeartbeat = intent?.action == ACTION_SEND_HEARTBEAT
        scope.launch {
            refreshStatus(applicationContext)
            if (sendHeartbeat) dispatchHeartbeatOnce(applicationContext)
        }
        return START_STICKY
    }

    override fun onDestroy() {
        isRunning = false
        unregisterSafely()
        releaseChargingWakeLock()
        releaseWifiLockSafely()
        heartbeatJob?.cancel()
        scope.cancel()
        PhoneVoiceAnnouncer.shutdown()
        super.onDestroy()
    }

    private fun registerPowerReceiver() {
        val receiver = object : BroadcastReceiver() {
            override fun onReceive(context: Context, intent: Intent?) {
                when (intent?.action) {
                    Intent.ACTION_POWER_CONNECTED -> applyPowerLocks(true)
                    Intent.ACTION_POWER_DISCONNECTED -> applyPowerLocks(false)
                }
            }
        }
        val filter = IntentFilter().apply {
            addAction(Intent.ACTION_POWER_CONNECTED)
            addAction(Intent.ACTION_POWER_DISCONNECTED)
        }
        ContextCompat.registerReceiver(this, receiver, filter, ContextCompat.RECEIVER_NOT_EXPORTED)
        powerReceiver = receiver
    }

    private fun registerNetworkCallback() {
        val cm = getSystemService(ConnectivityManager::class.java) ?: return
        val callback = object : ConnectivityManager.NetworkCallback() {
            override fun onAvailable(network: Network) {
                scope.launch {
                    try {
                        SyncDepositsWorker.flushNow(applicationContext)
                        dispatchHeartbeatOnce(applicationContext)
                    } catch (e: CancellationException) {
                        throw e
                    } catch (_: Exception) {
                    }
                }
            }
        }
        try {
            cm.registerDefaultNetworkCallback(callback)
            networkCallback = callback
        } catch (_: Exception) {
        }
    }

    private fun unregisterSafely() {
        try {
            powerReceiver?.let { unregisterReceiver(it) }
            networkCallback?.let {
                getSystemService(ConnectivityManager::class.java)?.unregisterNetworkCallback(it)
            }
        } catch (_: Exception) {
        } finally {
            powerReceiver = null
            networkCallback = null
        }
    }

    /**
     * Con cargador y la opción activa mantiene CPU y Wi-Fi despiertos. En Android 8-9 el
     * Wi-Fi de alto rendimiento se conserva siempre, como antes.
     */
    private fun applyPowerLocks(pluggedIn: Boolean) {
        val keepAwake = pluggedIn && try {
            SecureConfigStore.getInstance(this).isKeepAwakeWhileChargingEnabled()
        } catch (_: Exception) {
            true
        }
        if (keepAwake) acquireChargingWakeLock() else releaseChargingWakeLock()
        if (keepAwake || Build.VERSION.SDK_INT < Build.VERSION_CODES.Q) {
            acquireWifiLockSafely()
        } else {
            releaseWifiLockSafely()
        }
    }

    private fun acquireChargingWakeLock() {
        if (chargingWakeLock?.isHeld == true) return
        try {
            chargingWakeLock = getSystemService(PowerManager::class.java)
                ?.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "NequiPayPOS:ChargingAwake")
                ?.apply {
                    setReferenceCounted(false)
                    acquire()
                }
        } catch (_: Exception) {
        }
    }

    private fun releaseChargingWakeLock() {
        try {
            if (chargingWakeLock?.isHeld == true) {
                chargingWakeLock?.release()
            }
        } catch (_: Exception) {
        } finally {
            chargingWakeLock = null
        }
    }

    @Suppress("DEPRECATION")
    private fun acquireWifiLockSafely() {
        if (wifiLock?.isHeld == true) return
        try {
            val wm = applicationContext.getSystemService(Context.WIFI_SERVICE) as? WifiManager ?: return
            val mode = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                WifiManager.WIFI_MODE_FULL_LOW_LATENCY
            } else {
                WifiManager.WIFI_MODE_FULL_HIGH_PERF
            }
            wifiLock = wm.createWifiLock(mode, "NequiPayPOS:WifiKeepAlive").apply {
                setReferenceCounted(false)
                acquire()
            }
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
                refreshStatus(applicationContext)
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

    companion object {
        private const val CHANNEL_ID = "nequipos_foreground_channel"
        private const val ALERTS_CHANNEL_ID = "nequipos_alerts_channel"
        private const val ALERT_ID_BASE = 4100
        private val ALERT_KEYS = listOf(
            "nequi_disabled", "nequi_stopped", "push_asleep", "nequi_battery", "power_save", "data_saver"
        )
        private const val NOTIFICATION_ID = 4091
        private const val ACTION_SEND_HEARTBEAT = "com.nequipos.agent.action.SEND_HEARTBEAT"
        private const val ACTION_REFRESH_POWER_LOCKS = "com.nequipos.agent.action.REFRESH_POWER_LOCKS"

        @Volatile
        private var isRunning = false

        /** Actualiza la notificación persistente y lanza las alertas que correspondan. */
        suspend fun refreshStatus(context: Context) {
            val appCtx = context.applicationContext
            try {
                val pending = AppDatabase.getInstance(appCtx).pendingDepositDao().countPending()
                val health = NequiHealthMonitor.inspect(appCtx)
                // Sin el servicio vivo, notify dejaría un aviso fijo que nadie actualiza
                if (isRunning) {
                    appCtx.getSystemService(NotificationManager::class.java)?.notify(
                        NOTIFICATION_ID,
                        buildPersistentNotification(appCtx, currentStatusText(appCtx, pending, health))
                    )
                }
                postAlerts(appCtx, health)
            } catch (e: CancellationException) {
                throw e
            } catch (_: Exception) {
            }
        }

        private fun isListenerEnabled(context: Context): Boolean {
            val component = ComponentName(context, NequiNotificationListenerService::class.java).flattenToString()
            val raw = Settings.Secure.getString(context.contentResolver, "enabled_notification_listeners").orEmpty()
            return raw.split(":").any { it.equals(component, ignoreCase = true) }
        }

        private fun currentStatusText(
            context: Context,
            pendingCount: Int,
            health: NequiHealthStatus? = null
        ): ForegroundStatusText = NequiHealthMonitor.foregroundStatusText(
            listenerEnabled = isListenerEnabled(context),
            listenerConnected = NequiNotificationListenerService.isConnected,
            status = health,
            serverConfigured = try {
                SecureConfigStore.getInstance(context).getServerConfig().isConfigured
            } catch (_: Exception) {
                false
            },
            pendingCount = pendingCount
        )

        private fun openConfigIntent(context: Context): PendingIntent = PendingIntent.getActivity(
            context,
            0,
            Intent(context, ConfigActivity::class.java),
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT
        )

        private fun buildPersistentNotification(context: Context, status: ForegroundStatusText): Notification =
            NotificationCompat.Builder(context, CHANNEL_ID)
                .setContentTitle(status.title)
                .setContentText(status.text)
                .setStyle(NotificationCompat.BigTextStyle().bigText(status.text))
                .setSmallIcon(R.drawable.ic_notification)
                .setOngoing(true)
                .setOnlyAlertOnce(true)
                .setPriority(NotificationCompat.PRIORITY_LOW)
                .setContentIntent(openConfigIntent(context))
                .build()

        @Synchronized
        private fun postAlerts(context: Context, health: NequiHealthStatus) {
            val manager = context.getSystemService(NotificationManager::class.java) ?: return
            val alerts = NequiHealthMonitor.activeAlerts(health)
            ALERT_KEYS.forEachIndexed { index, key ->
                if (alerts.none { it.key == key }) manager.cancel(ALERT_ID_BASE + index)
            }
            // Sin permiso no se marca como avisado, para alertar en cuanto lo den
            if (alerts.isEmpty() || !NotificationManagerCompat.from(context).areNotificationsEnabled()) return

            manager.createNotificationChannel(
                NotificationChannel(ALERTS_CHANNEL_ID, "Alertas de Nequi", NotificationManager.IMPORTANCE_HIGH)
                    .apply { description = "Problemas que pueden impedir la captura de pagos." }
            )
            val store = SecureConfigStore.getInstance(context)
            val openNequi = NequiHealthMonitor.buildOpenNequiIntent(context)?.let {
                PendingIntent.getActivity(
                    context,
                    1,
                    it,
                    PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT
                )
            }
            val now = System.currentTimeMillis()
            for (alert in alerts) {
                if (!NequiHealthMonitor.shouldAlert(store.getLastNequiAlertAt(alert.key), now)) continue
                val builder = NotificationCompat.Builder(context, ALERTS_CHANNEL_ID)
                    .setContentTitle(alert.title)
                    .setContentText(alert.text)
                    .setStyle(NotificationCompat.BigTextStyle().bigText(alert.text))
                    .setSmallIcon(R.drawable.ic_notification)
                    .setPriority(NotificationCompat.PRIORITY_HIGH)
                    .setAutoCancel(true)
                    .setContentIntent(openConfigIntent(context))
                if (openNequi != null) builder.addAction(0, "Abrir Nequi", openNequi)
                manager.notify(ALERT_ID_BASE + ALERT_KEYS.indexOf(alert.key), builder.build())
                store.setLastNequiAlertAt(alert.key, now)
            }
        }

        /** Llamar tras cambiar la opción de mantener despierto al cargar. */
        fun refreshPowerLocks(context: Context) {
            val intent = Intent(context, AgentForegroundService::class.java).apply {
                action = ACTION_REFRESH_POWER_LOCKS
            }
            try {
                ContextCompat.startForegroundService(context, intent)
            } catch (_: Exception) {
            }
        }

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
            val store = SecureConfigStore.getInstance(appCtx)
            val cfg = store.getServerConfig()
            if (!cfg.isConfigured) return false

            val listenerEnabled = isListenerEnabled(appCtx)
            val health = try {
                NequiHealthMonitor.inspect(appCtx)
            } catch (_: Exception) {
                null
            }
            val nequi = health?.takeIf { it.installed }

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
                    nequiInstalled = health?.installed,
                    nequiEnabled = nequi?.enabled,
                    nequiForceStopped = nequi?.forceStopped,
                    nequiBatteryUnrestricted = nequi?.batteryUnrestricted,
                    powerSaveMode = health?.powerSaveMode,
                    dataSaverEnabled = health?.dataSaverEnabled,
                    isCharging = health?.isCharging,
                    nequiPushSuspectedAsleep = health?.pushSuspectedAsleep,
                    lastNequiNotificationAt = health?.lastNequiNotifEpochMs
                        ?.takeIf { it > 0L }
                        ?.let { Instant.ofEpochMilli(it).toString() }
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
