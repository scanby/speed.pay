package com.nequipos.agent.service

import android.app.Notification
import android.content.ComponentName
import android.content.Context
import android.os.PowerManager
import android.service.notification.NotificationListenerService
import android.service.notification.StatusBarNotification
import com.nequipos.agent.data.local.AppDatabase
import com.nequipos.agent.data.local.PendingDepositEntity
import com.nequipos.agent.data.local.SecureConfigStore
import com.nequipos.agent.data.remote.DepositSyncManager
import com.nequipos.agent.data.remote.SyncQueueResult
import com.nequipos.agent.domain.parser.NequiNotificationParser
import com.nequipos.agent.worker.SyncDepositsWorker
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.launch
import java.time.Instant
import java.time.ZoneOffset
import java.time.format.DateTimeFormatter
import java.util.concurrent.atomic.AtomicReference

class NequiNotificationListenerService : NotificationListenerService() {

    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)

    override fun onListenerConnected() {
        super.onListenerConnected()
        isConnected = true
        activeInstance.set(this)
        AgentForegroundService.ensureRunning(applicationContext)
        val store = SecureConfigStore(applicationContext)
        if (store.isAutoClearNequiEnabled()) {
            trimExcessNequiNotificationsIfNeeded(store, excludeKey = null)
        }
        store.appendDiagnosticEvent(
            "Listener conectado y escuchando Nequi"
        )
        AgentForegroundService.triggerHeartbeatNow(applicationContext)
    }

    override fun onListenerDisconnected() {
        isConnected = false
        activeInstance.compareAndSet(this, null)
        SecureConfigStore(applicationContext).appendDiagnosticEvent(
            "Listener desconectado; solicitando reconexión"
        )
        AgentForegroundService.triggerHeartbeatNow(applicationContext)
        requestRebind(ComponentName(this, NequiNotificationListenerService::class.java))
        super.onListenerDisconnected()
    }

    override fun onNotificationPosted(sbn: StatusBarNotification?) {
        val statusNotification = sbn ?: return
        if (!NequiNotificationParser.isNequiPackage(statusNotification.packageName)) {
            return
        }

        val notif = statusNotification.notification ?: return
        // Ignora notificaciones continuas de sistema o encabezados agrupados vacíos
        if ((notif.flags and Notification.FLAG_ONGOING_EVENT) != 0) {
            return
        }
        if ((notif.flags and Notification.FLAG_GROUP_SUMMARY) != 0) {
            return
        }

        val extras = notif.extras ?: return
        val title = extras.getCharSequence(Notification.EXTRA_TITLE)?.toString().orEmpty()
        val text = extras.getCharSequence(Notification.EXTRA_TEXT)?.toString().orEmpty()
        val bigText = extras.getCharSequence(Notification.EXTRA_BIG_TEXT)?.toString().orEmpty()
        val subText = extras.getCharSequence(Notification.EXTRA_SUB_TEXT)?.toString().orEmpty()
        val textLines = extras.getCharSequenceArray(Notification.EXTRA_TEXT_LINES)
            ?.joinToString(" ") { it?.toString().orEmpty() }
            .orEmpty()
        val ticker = notif.tickerText?.toString().orEmpty()

        val bodyParts = listOf(bigText, text, subText, textLines, ticker)
            .map { it.trim() }
            .filter { it.isNotEmpty() }
            .distinct()
        val body = bodyParts.joinToString(" ")

        val capturedMs = statusNotification.postTime
        val notifKey = statusNotification.key
        val store = SecureConfigStore(applicationContext)
        val parsed = NequiNotificationParser.parse(title, body, capturedMs)
        if (parsed == null) {
            val preview = listOf(title, body).filter { it.isNotBlank() }.joinToString(" | ").take(90)
            if (preview.isNotBlank()) {
                store.appendDiagnosticEvent("Nequi ignorada (${statusNotification.packageName}): $preview")
            }
            if (store.isAutoClearNequiEnabled()) {
                trimExcessNequiNotificationsIfNeeded(store, excludeKey = null)
            }
            return
        }

        val config = store.getServerConfig()
        val isoTimestamp = DateTimeFormatter.ISO_INSTANT.format(
            Instant.ofEpochMilli(parsed.capturedAtEpochMs).atOffset(ZoneOffset.UTC)
        )

        scope.launch {
            val pm = applicationContext.getSystemService(PowerManager::class.java)
            val wakeLock = try {
                pm?.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "NequiPayPOS:DepositCaptureLock")?.apply {
                    setReferenceCounted(false)
                    acquire(15_000L)
                }
            } catch (_: Exception) {
                null
            }

            try {
                val dao = AppDatabase.getInstance(applicationContext).pendingDepositDao()
                dao.insert(
                    PendingDepositEntity(
                        accountAlias = config.accountAlias,
                        senderName = parsed.senderName,
                        amountCop = parsed.amountCop.toPlainString(),
                        rawNotification = parsed.rawNotification,
                        capturedAtIso = isoTimestamp,
                        capturedAtEpochMs = parsed.capturedAtEpochMs,
                        source = "ANDROID_NOTIFICATION"
                    )
                )

                val cleared = if (store.isAutoClearNequiEnabled()) {
                    val didCancel = safeCancelNotification(notifKey)
                    trimExcessNequiNotificationsIfNeeded(store, excludeKey = notifKey)
                    didCancel
                } else {
                    false
                }

                val clearTag = if (cleared) " (auto-limpiada)" else ""
                store.appendDiagnosticEvent(
                    "Capturado $${parsed.amountCop.toPlainString()} de ${parsed.senderName}$clearTag"
                )

                val result = DepositSyncManager.syncPendingQueue(applicationContext)
                if (result !is SyncQueueResult.AllSynced) {
                    SyncDepositsWorker.enqueue(applicationContext)
                }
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

    override fun onDestroy() {
        isConnected = false
        activeInstance.compareAndSet(this, null)
        scope.cancel()
        super.onDestroy()
    }

    private fun safeCancelNotification(key: String?): Boolean {
        if (key.isNullOrBlank()) return false
        return try {
            cancelNotification(key)
            true
        } catch (_: Exception) {
            false
        }
    }

    private fun getActiveNequiItems(): List<StatusBarNotification> {
        return try {
            activeNotifications
                ?.filter { sbn ->
                    val flags = sbn.notification?.flags ?: 0
                    NequiNotificationParser.isNequiPackage(sbn.packageName) &&
                        (flags and Notification.FLAG_ONGOING_EVENT) == 0 &&
                        (flags and Notification.FLAG_GROUP_SUMMARY) == 0
                }
                .orEmpty()
        } catch (_: Exception) {
            emptyList()
        }
    }

    private fun trimExcessNequiNotificationsIfNeeded(store: SecureConfigStore, excludeKey: String?) {
        val nequiNotifs = getActiveNequiItems()
            .filter { it.key != excludeKey }
            .sortedBy { it.postTime }

        if (nequiNotifs.size < AUTO_TRIM_THRESHOLD) return

        val excessCount = nequiNotifs.size - AUTO_TRIM_KEEP_COUNT
        var cancelledCount = 0
        for (item in nequiNotifs.take(excessCount)) {
            if (safeCancelNotification(item.key)) {
                cancelledCount++
            }
        }
        if (cancelledCount > 0) {
            store.appendDiagnosticEvent(
                "Limpieza preventiva: $cancelledCount notifs Nequi antiguas removidas (evita límite 25)"
            )
        }
    }

    private fun clearAllNequiInternal(): Int {
        val items = getActiveNequiItems()
        var cleared = 0
        for (item in items) {
            if (safeCancelNotification(item.key)) {
                cleared++
            }
        }
        return cleared
    }

    companion object {
        private const val AUTO_TRIM_THRESHOLD = 15
        private const val AUTO_TRIM_KEEP_COUNT = 8

        private val activeInstance = AtomicReference<NequiNotificationListenerService?>(null)

        @Volatile
        var isConnected: Boolean = false
            private set

        fun requestRebindIfNeeded(context: Context) {
            if (!isConnected) {
                try {
                    requestRebind(ComponentName(context, NequiNotificationListenerService::class.java))
                } catch (_: Exception) {
                    // El sistema enlazará el servicio cuando el usuario habilite el permiso
                }
            }
        }

        fun getActiveNequiNotificationCount(): Int? {
            val svc = activeInstance.get() ?: return null
            return svc.getActiveNequiItems().size
        }

        fun clearAllNequiNotificationsNow(context: Context): Int {
            val svc = activeInstance.get() ?: return -1
            val cleared = svc.clearAllNequiInternal()
            if (cleared > 0) {
                SecureConfigStore(context).appendDiagnosticEvent(
                    "Limpieza manual: $cleared notificaciones de Nequi borradas"
                )
            }
            return cleared
        }
    }
}

