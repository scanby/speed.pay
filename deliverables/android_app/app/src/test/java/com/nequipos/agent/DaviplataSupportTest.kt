package com.nequipos.agent

import com.nequipos.agent.audio.PhoneSpeechDeduplicator
import com.nequipos.agent.audio.formatColombianSpeechPhrase
import com.nequipos.agent.audio.speechDedupKey
import com.nequipos.agent.domain.parser.NequiNotificationParser
import com.nequipos.agent.power.HealthSeverity
import com.nequipos.agent.power.NequiHealthMonitor
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.math.BigDecimal

class DaviplataSupportTest {

    private fun push(body: String, title: String = "DaviPlata") =
        NequiNotificationParser.parse(title, body, 1L, "DAVIPLATA")

    private fun assertDeposit(body: String, amount: String, sender: String) {
        val parsed = push(body)
        assertNotNull(body, parsed)
        assertEquals(body, BigDecimal(amount), parsed!!.amountCop)
        assertEquals(body, sender, parsed.senderName)
        assertEquals(body, "DAVIPLATA", parsed.provider)
    }

    @Test
    fun `recognizes DaviPlata packages`() {
        assertTrue(NequiNotificationParser.isDaviplataPackage("com.davivienda.daviplataapp"))
        assertTrue(NequiNotificationParser.isSupportedPaymentPackage("com.davivienda.daviplataapp"))
        assertTrue(NequiNotificationParser.isSupportedPaymentPackage("com.nequi.MobileApp"))
        assertFalse(NequiNotificationParser.isDaviplataPackage("com.davivienda.banking"))
        assertFalse(NequiNotificationParser.isDaviplataPackage(null))
        assertFalse(NequiNotificationParser.isNequiPackage("com.davivienda.daviplataapp"))
        assertFalse(NequiNotificationParser.isSupportedPaymentPackage("com.whatsapp"))
        assertEquals("DAVIPLATA", NequiNotificationParser.detectProviderFromPackage("com.davivienda.daviplataapp"))
        assertEquals("NEQUI", NequiNotificationParser.detectProviderFromPackage("com.nequi.MobileApp"))
    }

    @Test
    fun `parses DaviPlata push formats`() {
        val generic = "Cliente DaviPlata"
        assertDeposit("InfoDaviPlata: Le han abonado \$50.000 a su DaviPlata el 26/12/2026.", "50000", generic)
        assertDeposit("InfoDaviPlata: Ha recibido una transferencia por Transfiya por valor de \$35.000.", "35000", generic)
        assertDeposit("Carlos te pasó \$40.000", "40000", "Carlos")
        assertDeposit("Te pasaron \$40.000 en tu DaviPlata", "40000", generic)
        assertDeposit("Recibiste un pago QR por \$18.000 en tu DaviPlata", "18000", generic)
        assertDeposit("Abono a tu DaviPlata por \$60.000", "60000", generic)
        assertDeposit("Recibiste \$25.000 de Ana Ruiz en tu DaviPlata", "25000", "Ana Ruiz")
    }

    @Test
    fun `parses SMS from every official DaviPlata short code`() {
        for (sender in listOf("85888", "87718", "89899")) {
            val parsed = NequiNotificationParser.parseSms(
                sender, "InfoDaviPlata: Le han abonado \$50.000 a su DaviPlata.", 1L
            )
            assertNotNull(sender, parsed)
            assertEquals("DAVIPLATA", parsed!!.provider)
            assertEquals("Cliente DaviPlata", parsed.senderName)
            assertEquals(BigDecimal("50000"), parsed.amountCop)
        }
        val qr = NequiNotificationParser.parseSms("85888", "DaviPlata: Recibiste un pago QR por \$18.000", 1L)
        assertEquals("Cliente DaviPlata QR/SMS", qr!!.senderName)
        assertEquals("NEQUI", NequiNotificationParser.parseSms("85954", "Recibiste \$1.000 de Ana", 1L)!!.provider)
    }

    @Test
    fun `rejects SMS from unofficial senders or without DaviPlata mention`() {
        val body = "InfoDaviPlata: Le han abonado \$50.000 a su DaviPlata."
        for (sender in listOf("3001234567", "85954x", "8588", "DaviPlata", "", null)) {
            assertNull("remitente $sender", NequiNotificationParser.parseSms(sender, body, 1L))
        }
        assertNull(NequiNotificationParser.parseSms("85888", "Recibiste \$50.000", 1L))
    }

    @Test
    fun `rejects smishing`() {
        val base = "DaviPlata: Te pasaron \$40.000."
        for (tail in listOf(
            "http://x.co", "https://x.co", "www.x.co", "bit.ly/a", "Haz clic", "Ingresa aquí",
            "Transferencia retenida", "Pago retenido", "Debe aceptar"
        )) {
            assertNull(tail, NequiNotificationParser.parseSms("85888", "$base $tail", 1L))
        }
        for (tail in listOf("http://x.co", "https://x.co", "retenida")) {
            assertNull(tail, push("$base $tail"))
        }
    }

    @Test
    fun `rejects DaviPlata outgoing movements`() {
        assertNull(push("Pasaste \$40.000 a Carlos"))
        assertNull(push("Transferiste \$40.000 desde tu DaviPlata"))
        assertNull(push("Código para sacar plata por \$40.000"))
        assertNull(push("Abono a tu préstamo por \$40.000"))
    }

    @Test
    fun `speaks the provider name`() {
        assertEquals("Aviso DaviPlata: veinte mil pesos.", formatColombianSpeechPhrase("20000", provider = "DAVIPLATA"))
        assertEquals("Aviso Nequi: veinte mil pesos.", formatColombianSpeechPhrase("20000"))
    }

    @Test
    fun `same amount from Nequi and DaviPlata is spoken twice`() {
        val dedup = PhoneSpeechDeduplicator(clockMs = { 1L })
        assertTrue(dedup.shouldSpeak(speechDedupKey("20000"), "push"))
        assertTrue(dedup.shouldSpeak(speechDedupKey("20000.00", provider = "DAVIPLATA"), "sms"))
        assertFalse(dedup.shouldSpeak(speechDedupKey("20000.00"), "sms"))
        assertFalse(dedup.shouldSpeak(speechDedupKey("20000", provider = "DAVIPLATA"), "push"))
    }

    @Test
    fun `health only mentions DaviPlata when installed`() {
        val (_, nequiOnly) = NequiHealthMonitor.computeSeverityAndWarnings(
            true, true, false, true, false, false, false, 0
        )
        assertTrue(nequiOnly.isEmpty())
        val (severity, daviOnly) = NequiHealthMonitor.computeSeverityAndWarnings(
            false, false, false, null, false, false, false, 0,
            daviplataInstalled = true, daviplataForceStopped = true, daviplataBatteryUnrestricted = false
        )
        assertEquals(HealthSeverity.WARNING, severity)
        assertEquals(2, daviOnly.size)
        assertTrue(daviOnly.all { it.startsWith("DaviPlata") })
    }
}
