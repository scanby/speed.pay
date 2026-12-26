package com.nequipos.agent.service

import android.app.AlarmManager
import android.app.PendingIntent
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.net.ConnectivityManager
import android.os.PowerManager
import android.os.SystemClock
import com.nequipos.agent.data.local.SecureConfigStore
import com.nequipos.agent.power.NequiHealthMonitor
import com.nequipos.agent.power.canScheduleExactAlarmsCompat
import com.nequipos.agent.worker.SyncDepositsWorker
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.launch
import kotlinx.coroutines.withTimeoutOrNull

/**
 * Alarma que atraviesa Doze: cada disparo revive el agente, vacía la cola y programa la
 * siguiente. En Doze profundo Android espacia estas alarmas a unos 9 minutos.
 */
class PowerWatchdogReceiver : BroadcastReceiver() {

    override fun onReceive(context: Context, intent: Intent?) {
        val appCtx = context.applicationContext
        if (intent?.action == ACTION_CHECK_NEQUI_PUSH) {
            checkNequiPush(appCtx, intent.getLongExtra(EXTRA_SMS_AT_MS, 0L))
            return
        }
        schedule(appCtx)
        AgentForegroundService.ensureRunning(appCtx)
        NequiNotificationListenerService.requestRebindIfNeeded(appCtx)
        try {
            // Respaldo duradero por si el envío directo no alcanza a terminar
            SyncDepositsWorker.enqueue(appCtx)
        } catch (_: Exception) {
        }

        runWithWakeLock(appCtx) {
            if (appCtx.getSystemService(ConnectivityManager::class.java)?.activeNetwork != null) {
                SyncDepositsWorker.flushNow(appCtx)
                AgentForegroundService.dispatchHeartbeatOnce(appCtx)
            }
            AgentForegroundService.refreshStatus(appCtx)
        }
    }

    /** Llegó un SMS oficial: si no hubo push de Nequi, probablemente está suspendido. */
    private fun checkNequiPush(appCtx: Context, smsAtMs: Long) {
        if (smsAtMs <= 0L) return
        runWithWakeLock(appCtx) {
            // Sin lector conectado no se puede saber si el push llegó
            if (!NequiNotificationListenerService.isConnected) return@runWithWakeLock
            if (!NequiHealthMonitor.inspect(appCtx).installed) return@runWithWakeLock
            val store = SecureConfigStore.getInstance(appCtx)
            if (!NequiHealthMonitor.isPushMissing(store.getLastNequiNotifEpochMs(), smsAtMs)) return@runWithWakeLock
            store.setNequiPushSuspectedAsleep(true)
            store.appendDiagnosticEvent("SMS de pago sin aviso de Nequi: revisa que no esté suspendido")
            // La alerta va primero: el latido puede agotar el tiempo si el servidor no responde
            AgentForegroundService.refreshStatus(appCtx)
            AgentForegroundService.dispatchHeartbeatOnce(appCtx)
        }
    }

    private fun runWithWakeLock(appCtx: Context, block: suspend () -> Unit) {
        val wakeLock = try {
            appCtx.getSystemService(PowerManager::class.java)
                ?.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "NequiPayPOS:Watchdog")
                ?.apply {
                    setReferenceCounted(false)
                    acquire(WORK_TIMEOUT_MS + 1_000L)
                }
        } catch (_: Exception) {
            null
        }
        val pending = goAsync()
        CoroutineScope(SupervisorJob() + Dispatchers.IO).launch {
            try {
                withTimeoutOrNull(WORK_TIMEOUT_MS) { block() }
            } catch (_: Exception) {
            } finally {
                try {
                    if (wakeLock?.isHeld == true) wakeLock.release()
                } catch (_: Exception) {
                }
                pending.finish()
            }
        }
    }

    companion object {
        private const val INTERVAL_MS = 5 * 60_000L
        private const val WORK_TIMEOUT_MS = 9_000L
        private const val REQUEST_CODE = 4093
        private const val PUSH_CHECK_REQUEST_CODE = 4094
        private const val PUSH_CHECK_DELAY_MS = 45_000L
        private const val ACTION_CHECK_NEQUI_PUSH = "com.nequipos.agent.action.CHECK_NEQUI_PUSH"
        private const val EXTRA_SMS_AT_MS = "sms_at_ms"

        /** Programa (o reemplaza) la próxima alarma. */
        fun schedule(context: Context) {
            val appCtx = context.applicationContext
            val operation = PendingIntent.getBroadcast(
                appCtx,
                REQUEST_CODE,
                Intent(appCtx, PowerWatchdogReceiver::class.java),
                PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT
            )
            setAlarm(appCtx, INTERVAL_MS, operation)
        }

        /** Comprueba en 45 s si el SMS recibido en [smsAtMs] vino acompañado del push. */
        fun schedulePushCheck(context: Context, smsAtMs: Long) {
            val appCtx = context.applicationContext
            val operation = PendingIntent.getBroadcast(
                appCtx,
                PUSH_CHECK_REQUEST_CODE,
                Intent(appCtx, PowerWatchdogReceiver::class.java)
                    .setAction(ACTION_CHECK_NEQUI_PUSH)
                    .putExtra(EXTRA_SMS_AT_MS, smsAtMs),
                PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT
            )
            setAlarm(appCtx, PUSH_CHECK_DELAY_MS, operation)
        }

        private fun setAlarm(appCtx: Context, delayMs: Long, operation: PendingIntent) {
            val alarms = appCtx.getSystemService(AlarmManager::class.java) ?: return
            val triggerAt = SystemClock.elapsedRealtime() + delayMs
            if (canScheduleExactAlarmsCompat(appCtx)) {
                try {
                    alarms.setExactAndAllowWhileIdle(AlarmManager.ELAPSED_REALTIME_WAKEUP, triggerAt, operation)
                    return
                } catch (_: SecurityException) {
                    // El permiso se revocó entre la comprobación y la llamada
                }
            }
            alarms.setAndAllowWhileIdle(AlarmManager.ELAPSED_REALTIME_WAKEUP, triggerAt, operation)
        }
    }
}
