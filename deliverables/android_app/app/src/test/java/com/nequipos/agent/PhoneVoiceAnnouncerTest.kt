package com.nequipos.agent

import com.nequipos.agent.audio.PhoneSpeechDeduplicator
import com.nequipos.agent.audio.amountCopToSpanishWords
import com.nequipos.agent.audio.formatColombianSpeechPhrase
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Test
import java.math.BigDecimal

class PhoneVoiceAnnouncerTest {

    private fun words(value: String) = amountCopToSpanishWords(BigDecimal(value))

    @Test
    fun amountsInWords() {
        assertEquals("cero pesos", words("0"))
        assertEquals("un peso", words("1"))
        assertEquals("veintiún pesos", words("21"))
        assertEquals("ciento un pesos", words("101"))
        assertEquals("mil pesos", words("1000"))
        assertEquals("quince mil pesos", words("15000"))
        assertEquals("veintiún mil pesos", words("21000"))
        assertEquals("treinta y un mil quinientos pesos", words("31500"))
        assertEquals("cien mil pesos", words("100000"))
        assertEquals("un millón de pesos", words("1000000"))
        assertEquals("un millón mil pesos", words("1001000"))
        assertEquals("dos millones quinientos mil pesos", words("2500000"))
        assertEquals("veintiún millones de pesos", words("21000000"))
        assertEquals("mil millones de pesos", words("1000000000"))
    }

    @Test
    fun centsOnlyWhenPresent() {
        assertEquals("quince mil pesos", words("15000.00"))
        assertEquals("un peso con cincuenta centavos", words("1.50"))
        assertEquals("cero pesos con un centavo", words("0.01"))
    }

    @Test
    fun outOfRangeAmounts() {
        assertThrows(IllegalArgumentException::class.java) { words("-1") }
        assertThrows(IllegalArgumentException::class.java) { words("1000000001") }
        assertEquals("Aviso Nequi: pago recibido.", formatColombianSpeechPhrase("1000000001"))
    }

    @Test
    fun realAndTestPhrases() {
        assertEquals("Aviso Nequi: veinte mil pesos.", formatColombianSpeechPhrase("20000"))
        assertEquals(
            "Prueba de sonido: quince mil pesos. No es un pago.",
            formatColombianSpeechPhrase("15000.00", isTest = true)
        )
    }

    @Test
    fun sameKeyInsideAndOutsideWindow() {
        var now = 1_000L
        val dedup = PhoneSpeechDeduplicator(clockMs = { now })
        assertTrue(dedup.shouldSpeak("15000"))
        now += 89_999L
        assertFalse(dedup.shouldSpeak("15000"))
        now += 1L
        assertTrue(dedup.shouldSpeak("15000"))
    }

    @Test
    fun differentKeys() {
        val dedup = PhoneSpeechDeduplicator(clockMs = { 1_000L })
        assertTrue(dedup.shouldSpeak("15000"))
        assertTrue(dedup.shouldSpeak("20000"))
    }

    @Test
    fun pushAndSmsEchoSpeaksOncePerPayment() {
        val dedup = PhoneSpeechDeduplicator(clockMs = { 1_000L })
        // Dos clientes pagan lo mismo: suenan dos veces y sus dos SMS se callan
        assertTrue(dedup.shouldSpeak("5000", "push"))
        assertTrue(dedup.shouldSpeak("5000", "push"))
        assertFalse(dedup.shouldSpeak("5000", "sms"))
        assertFalse(dedup.shouldSpeak("5000", "sms"))
        assertTrue(dedup.shouldSpeak("5000", "sms"))
        assertFalse(dedup.shouldSpeak("5000", "push"))
    }
}
