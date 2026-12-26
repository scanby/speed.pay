package com.nequipos.agent

import com.nequipos.agent.domain.parser.CaptureLedger
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class CaptureLedgerTest {
    private var stored = ""
    private fun ledger(capacity: Int = 128) = CaptureLedger({ stored }, { stored = it }, capacity)
    private val text = "Recibiste un pago con QR de $18.000"

    @Test
    fun `captured notification is still known after the process restarts`() {
        val id = CaptureLedger.idFor("0|com.nequi|1", 1_000L, text)!!
        ledger().record(id)
        assertTrue(ledger().contains(id))
    }

    @Test
    fun `another payment with the same amount is not skipped`() {
        ledger().record(CaptureLedger.idFor("nequi|1", 1_000L, text)!!)
        assertFalse(ledger().contains(CaptureLedger.idFor("nequi|1", 2_000L, text)!!))
        assertFalse(ledger().contains(CaptureLedger.idFor("nequi|2", 1_000L, text)!!))
    }

    @Test
    fun `notification without its own time is never skipped`() {
        assertNull(CaptureLedger.idFor("nequi|1", 0L, text))
        assertNotNull(CaptureLedger.idFor("nequi|1", 1L, text))
    }

    @Test
    fun `oldest entries are dropped past capacity`() {
        val ledger = ledger(capacity = 2)
        listOf("a", "b", "c").forEach(ledger::record)
        assertFalse(ledger.contains("a"))
        assertTrue(ledger.contains("b"))
        assertTrue(ledger.contains("c"))
    }
}
