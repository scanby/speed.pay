package com.nequipos.agent.service

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.os.PowerManager
import android.provider.Telephony
import com.nequipos.agent.audio.PhoneVoiceAnnouncer
import com.nequipos.agent.data.local.AppDatabase
import com.nequipos.agent.data.local.PendingDepositEntity
import com.nequipos.agent.data.local.SecureConfigStore
import com.nequipos.agent.data.remote.DepositSyncManager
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
        val store = SecureConfigStore.getInstance(appCtx)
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
        if (store.isPhoneVoiceEnabled()) {
            PhoneVoiceAnnouncer.announcePayment(
                appCtx,
                parsed.amountCop.toPlainString(),
                channel = PhoneVoiceAnnouncer.CHANNEL_SMS,
                provider = parsed.provider
            )
        }
        val config = store.getServerConfig()
        val isoTimestamp = DateTimeFormatter.ISO_INSTANT.format(
            Instant.ofEpochMilli(parsed.capturedAtEpochMs).atOffset(ZoneOffset.UTC)
        )

        // Por alarma: el receptor no puede esperar 45 s vivo
        if (parsed.provider == NequiNotificationParser.PROVIDER_NEQUI) {
            PowerWatchdogReceiver.schedulePushCheck(appCtx, System.currentTimeMillis())
        }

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
                        source = "ANDROID_SMS",
                        provider = parsed.provider
                    )
                )
                // Antes del envío directo: si el proceso muere ahora, WorkManager lo termina
                SyncDepositsWorker.enqueue(appCtx)
                store.appendDiagnosticEvent(
                    "SMS capturado $${parsed.amountCop.toPlainString()} de ${parsed.senderName}"
                )
                DepositSyncManager.syncPendingQueue(appCtx)
            } catch (e: Exception) {
                store.appendDiagnosticEvent("Error procesando SMS ${NequiNotificationParser.providerDisplayName(parsed.provider)}: ${e.message ?: "desconocido"}")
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
