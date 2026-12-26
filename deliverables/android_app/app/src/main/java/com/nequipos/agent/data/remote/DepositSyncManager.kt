package com.nequipos.agent.data.remote

import android.content.Context
import com.nequipos.agent.data.local.AppDatabase
import com.nequipos.agent.data.local.PendingDepositEntity
import com.nequipos.agent.data.local.SecureConfigStore
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock

sealed class SyncQueueResult {
    data object AllSynced : SyncQueueResult()
    /** No queda nada por reintentar, pero [rejectedCount] avisos requieren revisión manual. */
    data class SyncedWithRejections(val syncedCount: Int, val rejectedCount: Int) : SyncQueueResult()
    data object NotConfigured : SyncQueueResult()
    data class Failed(val detail: String) : SyncQueueResult()

    val needsRetry: Boolean get() = this is NotConfigured || this is Failed
}

object DepositSyncManager {

    private val syncMutex = Mutex()

    suspend fun syncPendingQueue(context: Context): SyncQueueResult = syncMutex.withLock {
        val appCtx = context.applicationContext
        val dao = AppDatabase.getInstance(appCtx).pendingDepositDao()
        val store = SecureConfigStore.getInstance(appCtx)
        val config = store.getServerConfig()

        if (!config.isConfigured) {
            val msg = "Pendiente: falta configurar IP, Puerto o Token del servidor"
            store.setLastSyncStatus(msg)
            return SyncQueueResult.NotConfigured
        }

        val apiClient = PosApiClient()
        val queue = dao.getAllChronological()
        if (queue.isEmpty()) {
            return SyncQueueResult.AllSynced
        }

        return drainQueue(queue, send = { apiClient.sendDeposit(config, it) }) { item, res ->
            when (res) {
                is SendResult.Success -> {
                    dao.deleteById(item.id)
                    store.setLastSyncStatus("Último envío OK: $${item.amountCop} (${item.senderName})")
                    store.appendDiagnosticEvent("Enviado al servidor: $${item.amountCop}")
                }
                is SendResult.DuplicateIgnored -> {
                    dao.deleteById(item.id)
                    store.setLastSyncStatus("Duplicado omitido: $${item.amountCop}")
                }
                is SendResult.Rejected -> {
                    val reason = "Rechazado por el servidor (HTTP ${res.code}): $${item.amountCop} de ${item.senderName}"
                    dao.markRejected(item.id, reason)
                    store.setLastSyncStatus(reason)
                    store.appendDiagnosticEvent(reason)
                }
                is SendResult.TransientFailure -> {
                    dao.incrementRetry(item.id)
                    val detail = describeFailure(item, res)
                    store.setLastSyncStatus(detail)
                    store.appendDiagnosticEvent(detail)
                }
            }
        }
    }

    /** Reintenta también los avisos que el servidor rechazó antes (acción manual del usuario). */
    suspend fun retryRejectedAndSync(context: Context): SyncQueueResult {
        AppDatabase.getInstance(context.applicationContext).pendingDepositDao().requeueRejected()
        return syncPendingQueue(context)
    }

    /**
     * Envía la cola en orden. Un aviso con problemas propios (rechazado, cuenta inactiva o
     * error al procesarlo) no detiene a los siguientes; un fallo general sí, porque los
     * demás fallarían igual.
     */
    internal suspend fun drainQueue(
        queue: List<PendingDepositEntity>,
        send: suspend (PendingDepositEntity) -> SendResult,
        onResult: suspend (PendingDepositEntity, SendResult) -> Unit
    ): SyncQueueResult {
        var firstFailure: SyncQueueResult.Failed? = null
        var synced = 0
        var rejected = 0
        for (item in queue) {
            val res = send(item)
            onResult(item, res)
            if (res is SendResult.Success || res is SendResult.DuplicateIgnored) synced++
            if (res is SendResult.Rejected) rejected++
            if (res is SendResult.TransientFailure) {
                val failure = SyncQueueResult.Failed(describeFailure(item, res))
                if (res.code !in ITEM_SCOPED_FAILURES) return failure
                firstFailure = firstFailure ?: failure
            }
        }
        return firstFailure
            ?: if (rejected > 0) SyncQueueResult.SyncedWithRejections(synced, rejected) else SyncQueueResult.AllSynced
    }

    private val ITEM_SCOPED_FAILURES = setOf(403, 500)

    private fun describeFailure(item: PendingDepositEntity, res: SendResult.TransientFailure): String =
        when (res.code) {
            401 -> "Error HTTP 401: Token API incorrecto (escanea el QR nuevamente)"
            403 -> "Error HTTP 403: Cuenta '${item.accountAlias}' inactiva en servidor"
            else -> "Error de envío (HTTP ${res.code}): ${res.message}"
        }
}
