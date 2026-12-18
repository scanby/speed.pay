package com.nequipos.agent.service

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.os.PowerManager
import android.provider.Telephony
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
import kotlinx.coroutines.launch
import java.time.Instant
import java.time.ZoneOffset
import java.time.format.DateTimeFormatter

class NequiSmsReceiver : BroadcastReceiver() {

    override fun onReceive(context: Context, intent: Intent?) {
        if (intent?.action != Telephony.Sms.Intents.SMS_RECEIVED_ACTION) return

        val appCtx = context.applicationContext
        val store = SecureConfigStore(appCtx)
        if (!store.isSmsCaptureEnabled()) return

        val messages = try {
            Telephony.Sms.Intents.getMessagesFromIntent(intent)
        } catch (_: Exception) {
            return
        }
        if (messages.isNullOrEmpty()) return

        val sender = messages.firstOrNull()?.displayOriginatingAddress
            ?: messages.firstOrNull()?.originatingAddress
            ?: ""
        val fullBody = messages.joinToString("") { it.displayMessageBody ?: it.messageBody.orEmpty() }.trim()
        val capturedMs = messages.firstOrNull()?.timestampMillis?.takeIf { it > 0L }
            ?: System.currentTimeMillis()

        val parsed = NequiNotificationParser.parseSms(sender, fullBody, capturedMs) ?: return
        val config = store.getServerConfig()
        val isoTimestamp = DateTimeFormatter.ISO_INSTANT.format(
            Instant.ofEpochMilli(parsed.capturedAtEpochMs).atOffset(ZoneOffset.UTC)
        )

        val pendingResult = goAsync()
        val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
        scope.launch {
            val pm = appCtx.getSystemService(PowerManager::class.java)
            val wakeLock = try {
                pm?.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "NequiPayPOS:SmsCaptureLock")?.apply {
                    setReferenceCounted(false)
                    acquire(15_000L)
                }
            } catch (_: Exception) {
                null
            }

            try {
                val dao = AppDatabase.getInstance(appCtx).pendingDepositDao()
                dao.insert(
                    PendingDepositEntity(
                        accountAlias = config.accountAlias,
                        senderName = parsed.senderName,
                        amountCop = parsed.amountCop.toPlainString(),
                        rawNotification = parsed.rawNotification,
                        capturedAtIso = isoTimestamp,
                        capturedAtEpochMs = parsed.capturedAtEpochMs,
                        source = "ANDROID_SMS"
                    )
                )
                store.appendDiagnosticEvent(
                    "SMS capturado $${parsed.amountCop.toPlainString()} de ${parsed.senderName}"
                )
                val result = DepositSyncManager.syncPendingQueue(appCtx)
                if (result !is SyncQueueResult.AllSynced) {
                    SyncDepositsWorker.enqueue(appCtx)
                }
            } catch (e: Exception) {
                store.appendDiagnosticEvent("Error procesando SMS Nequi: ${e.message ?: "desconocido"}")
            } finally {
                try {
                    if (wakeLock?.isHeld == true) {
                        wakeLock.release()
                    }
                } catch (_: Exception) {
                }
                pendingResult.finish()
            }
        }
    }
}
