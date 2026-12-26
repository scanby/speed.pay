package com.nequipos.agent.service

import android.app.Notification
import android.content.ComponentName
import android.content.Context
import android.os.PowerManager
import android.service.notification.NotificationListenerService
import android.service.notification.StatusBarNotification
import com.nequipos.agent.audio.PhoneVoiceAnnouncer
import com.nequipos.agent.data.local.AppDatabase
import com.nequipos.agent.data.local.PendingDepositEntity
import com.nequipos.agent.data.local.SecureConfigStore
import com.nequipos.agent.data.remote.DepositSyncManager
import com.nequipos.agent.domain.model.ParsedNequiDeposit
import com.nequipos.agent.domain.parser.CaptureLedger
import com.nequipos.agent.domain.parser.NequiNotificationParser
import com.nequipos.agent.domain.parser.RepostFilter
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
        val store = SecureConfigStore.getInstance(applicationContext)
        store.appendDiagnosticEvent(
            "Listener conectado y escuchando Nequi / DaviPlata"
        )
        catchUpActiveNotifications(store)
        AgentForegroundService.triggerHeartbeatNow(applicationContext)
    }

    /** Recupera los pagos que llegaron mientras el listener estaba caído, y solo después limpia. */
    private fun catchUpActiveNotifications(store: SecureConfigStore) {
        val nequiActive = getActiveItems(NequiNotificationParser.PROVIDER_NEQUI)
        val active = (nequiActive + getActiveItems(NequiNotificationParser.PROVIDER_DAVIPLATA))
            .sortedBy { it.postTime }
        // Solo Nequi: un aviso de DaviPlata no prueba que los de Nequi estén llegando
        nequiActive.maxOfOrNull { it.postTime }?.let { recordNequiPush(store, it) }
        scope.launch {
            withCaptureWakeLock {
                for (item in active) {
                    val payment = readPayment(item, store, logIgnored = false) ?: continue
                    // Un aviso viejo dicho en voz alta parecería un pago nuevo en la caja
                    if (System.currentTimeMillis() - item.postTime <= CATCH_UP_VOICE_MAX_AGE_MS) {
                        announce(payment, store)
                    }
                    persist(payment, store)
                }
                if (store.isAutoClearNequiEnabled()) {
                    trimExcessNotificationsIfNeeded(store, NequiNotificationParser.PROVIDER_NEQUI, excludeKey = null)
                    trimExcessNotificationsIfNeeded(store, NequiNotificationParser.PROVIDER_DAVIPLATA, excludeKey = null)
                }
                DepositSyncManager.syncPendingQueue(applicationContext)
            }
        }
    }

    override fun onListenerDisconnected() {
        isConnected = false
        activeInstance.compareAndSet(this, null)
        SecureConfigStore.getInstance(applicationContext).appendDiagnosticEvent(
            "Listener desconectado; solicitando reconexión"
        )
        AgentForegroundService.triggerHeartbeatNow(applicationContext)
        requestRebind(ComponentName(this, NequiNotificationListenerService::class.java))
        super.onListenerDisconnected()
    }

    override fun onNotificationPosted(sbn: StatusBarNotification?) {
        val statusNotification = sbn ?: return
        if (!NequiNotificationParser.isSupportedPaymentPackage(statusNotification.packageName)) {
            return
        }

        val store = SecureConfigStore.getInstance(applicationContext)
        if (!NequiNotificationParser.isDaviplataPackage(statusNotification.packageName)) {
            recordNequiPush(store, System.currentTimeMillis())
        }
        val payment = readPayment(statusNotification, store, logIgnored = true) ?: return
        announce(payment, store)

        scope.launch {
            withCaptureWakeLock {
                persist(payment, store)
                DepositSyncManager.syncPendingQueue(applicationContext)
            }
        }
    }

    /** Cualquier aviso de Nequi, sea o no un pago, prueba que sus notificaciones están llegando. */
    private fun recordNequiPush(store: SecureConfigStore, postedAtMs: Long) {
        if (postedAtMs <= store.getLastNequiNotifEpochMs()) return
        store.setLastNequiNotifEpochMs(postedAtMs)
        if (store.isNequiPushSuspectedAsleep()) {
            store.setNequiPushSuspectedAsleep(false)
            AgentForegroundService.triggerHeartbeatNow(applicationContext)
        }
    }

    private class CapturedPayment(
        val parsed: ParsedNequiDeposit,
        val notifKey: String,
        val ledgerId: String?
    )

    /** Devuelve null si la notificación no es un pago o ya se capturó. */
    private fun readPayment(
        statusNotification: StatusBarNotification,
        store: SecureConfigStore,
        logIgnored: Boolean
    ): CapturedPayment? {
        val notif = statusNotification.notification ?: return null
        // Ignora notificaciones continuas de sistema o encabezados agrupados vacíos
        if ((notif.flags and Notification.FLAG_ONGOING_EVENT) != 0) {
            return null
        }
        if ((notif.flags and Notification.FLAG_GROUP_SUMMARY) != 0) {
            return null
        }

        val extras = notif.extras ?: return null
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
        val provider = NequiNotificationParser.detectProviderFromPackage(statusNotification.packageName)
        val parsed = NequiNotificationParser.parse(title, body, capturedMs, provider)
        if (parsed == null) {
            if (logIgnored) {
                val preview = listOf(title, body).filter { it.isNotBlank() }.joinToString(" | ").take(90)
                if (preview.isNotBlank()) {
                    store.appendDiagnosticEvent("${NequiNotificationParser.providerDisplayName(provider)} ignorada (${statusNotification.packageName}): $preview")
                }
                if (store.isAutoClearNequiEnabled()) {
                    trimExcessNotificationsIfNeeded(store, provider, excludeKey = null)
                }
            }
            return null
        }

        if (repostFilter.isRepost(notifKey, parsed.rawNotification, notif.`when`, capturedMs)) return null
        val ledgerId = CaptureLedger.idFor(notifKey, notif.`when`, parsed.rawNotification)
        if (ledgerId != null && ledger(store).contains(ledgerId)) return null

        return CapturedPayment(parsed, notifKey, ledgerId)
    }

    private fun announce(payment: CapturedPayment, store: SecureConfigStore) {
        if (!store.isPhoneVoiceEnabled()) return
        PhoneVoiceAnnouncer.announcePayment(
            applicationContext,
            payment.parsed.amountCop.toPlainString(),
            channel = PhoneVoiceAnnouncer.CHANNEL_PUSH,
            provider = payment.parsed.provider
        )
    }

    private suspend fun persist(payment: CapturedPayment, store: SecureConfigStore) {
        val parsed = payment.parsed
        val isoTimestamp = DateTimeFormatter.ISO_INSTANT.format(
            Instant.ofEpochMilli(parsed.capturedAtEpochMs).atOffset(ZoneOffset.UTC)
        )
        AppDatabase.getInstance(applicationContext).pendingDepositDao().insert(
            PendingDepositEntity(
                accountAlias = store.getServerConfig().accountAlias,
                senderName = parsed.senderName,
                amountCop = parsed.amountCop.toPlainString(),
                rawNotification = parsed.rawNotification,
                capturedAtIso = isoTimestamp,
                capturedAtEpochMs = parsed.capturedAtEpochMs,
                source = "ANDROID_NOTIFICATION",
                provider = parsed.provider
            )
        )
        payment.ledgerId?.let { ledger(store).record(it) }
        // Antes del envío directo: si el proceso muere ahora, WorkManager lo termina
        SyncDepositsWorker.enqueue(applicationContext)

        val cleared = if (store.isAutoClearNequiEnabled()) {
            val didCancel = safeCancelNotification(payment.notifKey)
            trimExcessNotificationsIfNeeded(store, parsed.provider, excludeKey = payment.notifKey)
            didCancel
        } else {
            false
        }

        val clearTag = if (cleared) " (auto-limpiada)" else ""
        store.appendDiagnosticEvent(
            "Capturado $${parsed.amountCop.toPlainString()} de ${parsed.senderName}$clearTag"
        )
    }

    private suspend fun withCaptureWakeLock(block: suspend () -> Unit) {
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
            block()
        } finally {
            try {
                if (wakeLock?.isHeld == true) {
                    wakeLock.release()
                }
            } catch (_: Exception) {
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

    private fun getActiveItems(provider: String): List<StatusBarNotification> {
        return try {
            activeNotifications
                ?.filter { sbn ->
                    val flags = sbn.notification?.flags ?: 0
                    NequiNotificationParser.isSupportedPaymentPackage(sbn.packageName) &&
                        NequiNotificationParser.detectProviderFromPackage(sbn.packageName) == provider &&
                        (flags and Notification.FLAG_ONGOING_EVENT) == 0 &&
                        (flags and Notification.FLAG_GROUP_SUMMARY) == 0
                }
                .orEmpty()
        } catch (_: Exception) {
            emptyList()
        }
    }

    /** El límite de avisos activos de Android es por app, así que se recorta cada una por separado. */
    private fun trimExcessNotificationsIfNeeded(store: SecureConfigStore, provider: String, excludeKey: String?) {
        val notifs = getActiveItems(provider)
            .filter { it.key != excludeKey }
            .sortedBy { it.postTime }

        if (notifs.size < AUTO_TRIM_THRESHOLD) return

        val excessCount = notifs.size - AUTO_TRIM_KEEP_COUNT
        var cancelledCount = 0
        for (item in notifs.take(excessCount)) {
            if (safeCancelNotification(item.key)) {
                cancelledCount++
            }
        }
        if (cancelledCount > 0) {
            store.appendDiagnosticEvent(
                "Limpieza preventiva: $cancelledCount notifs ${NequiNotificationParser.providerDisplayName(provider)} antiguas removidas (evita límite 25)"
            )
        }
    }

    private fun clearAllNequiInternal(): Int {
        val items = getActiveItems(NequiNotificationParser.PROVIDER_NEQUI) +
            getActiveItems(NequiNotificationParser.PROVIDER_DAVIPLATA)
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
        private const val CATCH_UP_VOICE_MAX_AGE_MS = 120_000L

        private val repostFilter = RepostFilter()

        @Volatile
        private var captureLedger: CaptureLedger? = null

        private fun ledger(store: SecureConfigStore): CaptureLedger =
            captureLedger ?: synchronized(this) {
                captureLedger ?: CaptureLedger(store::getCaptureLedger, store::setCaptureLedger)
                    .also { captureLedger = it }
            }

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
            return svc.getActiveItems(NequiNotificationParser.PROVIDER_NEQUI).size
        }

        fun clearAllNequiNotificationsNow(context: Context): Int {
            val svc = activeInstance.get() ?: return -1
            val cleared = svc.clearAllNequiInternal()
            if (cleared > 0) {
                SecureConfigStore.getInstance(context).appendDiagnosticEvent(
                    "Limpieza manual: $cleared notificaciones de Nequi / DaviPlata borradas"
                )
            }
            return cleared
        }
    }
}

