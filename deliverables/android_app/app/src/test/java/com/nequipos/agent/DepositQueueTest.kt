package com.nequipos.agent

import com.nequipos.agent.data.local.PendingDepositEntity
import com.nequipos.agent.data.remote.DepositSyncManager
import com.nequipos.agent.data.remote.SendResult
import com.nequipos.agent.data.remote.SyncQueueResult
import kotlinx.coroutines.runBlocking
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class DepositQueueTest {
    private val queue = (1L..3L).map {
        PendingDepositEntity(
            id = it, accountAlias = "Caja", senderName = "Ana", amountCop = "1000",
            rawNotification = "x", capturedAtIso = "2026-12-26T15:00:00Z", capturedAtEpochMs = it
        )
    }

    private fun drain(vararg codes: Int): Pair<SyncQueueResult, List<Long>> = runBlocking {
        val sent = mutableListOf<Long>()
        val result = DepositSyncManager.drainQueue(
            queue,
            send = { SendResult.fromHttp(codes[(it.id - 1).toInt()], "") }
        ) { item, _ -> sent.add(item.id) }
        result to sent
    }

    @Test
    fun `rejected deposit does not block the ones behind it`() {
        val (result, sent) = drain(422, 201, 409)
        assertEquals(SyncQueueResult.SyncedWithRejections(syncedCount = 2, rejectedCount = 1), result)
        assertFalse(result.needsRetry)
        assertEquals(listOf(1L, 2L, 3L), sent)
    }

    @Test
    fun `inactive account is retried later without blocking others`() {
        val (result, sent) = drain(403, 201, 201)
        assertTrue(result is SyncQueueResult.Failed)
        assertEquals(listOf(1L, 2L, 3L), sent)
    }

    @Test
    fun `wrong token or server down stops the queue`() {
        for (code in listOf(401, 404, 503)) {
            val (result, sent) = drain(code, 201, 201)
            assertTrue(result is SyncQueueResult.Failed)
            assertEquals(listOf(1L), sent)
        }
    }
}
