package com.nequipos.agent

import com.nequipos.agent.domain.parser.RepostFilter
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class RepostFilterTest {
    private val text = "Recibiste un pago con QR de $18.000"

    @Test
    fun `two equal payments are both kept`() {
        val filter = RepostFilter()
        assertFalse(filter.isRepost("nequi|1", text, 1_000L, 1_000L))
        assertFalse("otra notificación", filter.isRepost("nequi|2", text, 1_500L, 1_500L))
        assertFalse("misma clave, otro pago", filter.isRepost("nequi|1", text, 41_000L, 41_000L))
    }

    @Test
    fun `update of the same notification is ignored`() {
        val filter = RepostFilter()
        assertFalse(filter.isRepost("nequi|1", text, 1_000L, 1_000L))
        assertTrue("mismo evento", filter.isRepost("nequi|1", text, 1_000L, 60_000L))
        assertTrue("repetida al instante", filter.isRepost("nequi|1", text, 1_200L, 1_200L))
    }
}
