package com.nequipos.agent.audio

import android.content.Context
import android.media.AudioAttributes
import android.os.Handler
import android.os.Looper
import android.speech.tts.TextToSpeech
import android.util.Log
import java.math.BigDecimal
import java.math.RoundingMode
import java.util.Locale

private const val MAX_SPOKEN_COP = 1_000_000_000L

private val UNITS = listOf(
    "cero", "un", "dos", "tres", "cuatro", "cinco", "seis", "siete", "ocho", "nueve",
    "diez", "once", "doce", "trece", "catorce", "quince", "dieciséis", "diecisiete",
    "dieciocho", "diecinueve", "veinte", "veintiún", "veintidós", "veintitrés",
    "veinticuatro", "veinticinco", "veintiséis", "veintisiete", "veintiocho", "veintinueve"
)
private val TENS = listOf("", "", "", "treinta", "cuarenta", "cincuenta", "sesenta", "setenta", "ochenta", "noventa")
private val HUNDREDS = listOf(
    "", "ciento", "doscientos", "trescientos", "cuatrocientos", "quinientos",
    "seiscientos", "setecientos", "ochocientos", "novecientos"
)

/** 1..999, con "un"/"veintiún" porque siempre va delante de "mil", "millones" o "pesos". */
private fun belowThousand(n: Int): String {
    if (n == 100) return "cien"
    val rest = n % 100
    val restWords = when {
        rest == 0 -> ""
        rest < 30 -> UNITS[rest]
        rest % 10 == 0 -> TENS[rest / 10]
        else -> "${TENS[rest / 10]} y ${UNITS[rest % 10]}"
    }
    return listOf(HUNDREDS[n / 100], restWords).filter { it.isNotEmpty() }.joinToString(" ")
}

private fun belowMillion(n: Int): String {
    val thousands = n / 1000
    val rest = n % 1000
    val parts = mutableListOf<String>()
    if (thousands == 1) parts.add("mil")
    if (thousands > 1) parts.add("${belowThousand(thousands)} mil")
    if (rest > 0) parts.add(belowThousand(rest))
    return parts.joinToString(" ")
}

private fun pesosPhrase(pesos: Long): String {
    if (pesos == 0L) return "cero pesos"
    if (pesos == 1L) return "un peso"
    val millions = (pesos / 1_000_000L).toInt()
    val rest = (pesos % 1_000_000L).toInt()
    if (millions == 0) return "${belowMillion(rest)} pesos"
    val millionWords = if (millions == 1) "un millón" else "${belowMillion(millions)} millones"
    return if (rest == 0) "$millionWords de pesos" else "$millionWords ${belowMillion(rest)} pesos"
}

/** Monto en palabras con la moneda. Lanza [IllegalArgumentException] fuera de 0..1.000.000.000. */
fun amountCopToSpanishWords(amount: BigDecimal): String {
    require(amount.signum() >= 0 && amount <= BigDecimal.valueOf(MAX_SPOKEN_COP)) {
        "Monto fuera de rango"
    }
    val scaled = amount.setScale(2, RoundingMode.HALF_UP)
    val pesos = scaled.toLong()
    val cents = scaled.subtract(BigDecimal.valueOf(pesos)).movePointRight(2).toInt()
    val words = pesosPhrase(pesos)
    return when (cents) {
        0 -> words
        1 -> "$words con un centavo"
        else -> "$words con ${belowThousand(cents)} centavos"
    }
}

fun formatColombianSpeechPhrase(amountCop: String, isTest: Boolean = false, provider: String = "NEQUI"): String {
    val name = if (provider == "DAVIPLATA") "DaviPlata" else "Nequi"
    val words = amountCop.trim().toBigDecimalOrNull()
        ?.let { runCatching { amountCopToSpanishWords(it) }.getOrNull() }
    return if (isTest) {
        if (words == null) "Prueba de sonido. No es un pago." else "Prueba de sonido: $words. No es un pago."
    } else {
        // Un monto ilegible no debe callar el aviso
        if (words == null) "Aviso $name: pago recibido." else "Aviso $name: $words."
    }
}

/**
 * Evita hablar dos veces el mismo pago cuando llega por Push y por SMS.
 *
 * Con [channel] solo se calla el eco que llega por el *otro* canal, una vez por aviso: dos
 * clientes que pagan el mismo monto seguido suenan dos veces. Los reenvíos dentro de un mismo
 * canal ya los filtran RepostFilter y CaptureLedger. Sin canal, toda clave repetida se calla.
 */
class PhoneSpeechDeduplicator(
    private val windowMs: Long = 90_000L,
    private val clockMs: () -> Long = System::currentTimeMillis
) {
    private class Heard(val key: String, val channel: String?, val atMs: Long)

    private val heard = ArrayList<Heard>()

    @Synchronized
    fun shouldSpeak(key: String, channel: String? = null): Boolean {
        val now = clockMs()
        heard.removeAll { now - it.atMs >= windowMs }
        val echo = heard.indexOfFirst {
            it.key == key && (channel == null || it.channel == null || it.channel != channel)
        }
        if (echo >= 0) {
            if (channel != null) heard.removeAt(echo)
            return false
        }
        heard.add(Heard(key, channel, now))
        return true
    }
}

/** Clave anti-eco: el mismo monto por Nequi y por DaviPlata son dos pagos distintos. */
fun speechDedupKey(amountCop: String, dedupKey: String? = null, provider: String = "NEQUI"): String {
    val base = dedupKey?.takeIf { it.isNotBlank() }
        ?: amountCop.trim().toBigDecimalOrNull()?.stripTrailingZeros()?.toPlainString()
        ?: amountCop.trim()
    return "$provider|$base"
}

/** Voz local del celular con el motor TTS del sistema. Nada aquí puede tumbar la captura. */
object PhoneVoiceAnnouncer {

    const val CHANNEL_PUSH = "push"
    const val CHANNEL_SMS = "sms"

    private const val TAG = "PhoneVoice"
    private const val MAX_PENDING = 20
    private const val SPEECH_RATE = 1.04f
    private const val NO_ENGINE_MESSAGE =
        "No se pudo iniciar la voz del teléfono. Revisa Ajustes → Salida de texto a voz."
    private const val NO_SPANISH_MESSAGE =
        "Este teléfono no tiene voz en español instalada. Instálala en Ajustes → Salida de texto a voz."

    private class Utterance(val text: String, val onResult: ((Boolean, String) -> Unit)?)

    private val lock = Any()
    private val deduplicator = PhoneSpeechDeduplicator()
    private val pending = ArrayDeque<Utterance>()
    private var engine: TextToSpeech? = null
    private var ready = false
    private var utteranceSeq = 0

    fun announcePayment(
        context: Context,
        amountCop: String,
        isTest: Boolean = false,
        dedupKey: String? = null,
        channel: String? = null,
        provider: String = "NEQUI"
    ) {
        try {
            if (!isTest) {
                val key = speechDedupKey(amountCop, dedupKey, provider)
                if (!deduplicator.shouldSpeak(key, channel)) return
            }
            enqueue(context, Utterance(formatColombianSpeechPhrase(amountCop, isTest, provider), null))
        } catch (e: Exception) {
            Log.w(TAG, "No se pudo anunciar el pago", e)
        }
    }

    /** [onResult] llega en el hilo principal. */
    fun speakTest(context: Context, onResult: (Boolean, String) -> Unit) {
        try {
            enqueue(context, Utterance(formatColombianSpeechPhrase("15000", isTest = true), onResult))
        } catch (e: Exception) {
            Log.w(TAG, "No se pudo probar la voz", e)
            report(onResult, false, NO_ENGINE_MESSAGE)
        }
    }

    fun shutdown() {
        synchronized(lock) { release() }
    }

    private fun enqueue(context: Context, utterance: Utterance) {
        synchronized(lock) {
            val current = engine
            if (current != null && ready) {
                if (speak(current, utterance)) return
                // El motor se desconectó (p. ej. se actualizó): se crea otro y se reintenta
                release()
            }
            if (pending.size >= MAX_PENDING) pending.removeFirst()
            pending.addLast(utterance)
            if (engine == null) start(context.applicationContext)
        }
    }

    private fun start(appContext: Context) {
        var created: TextToSpeech? = null
        // Se publica en el hilo principal: onInit puede llamarse antes de que el constructor retorne
        created = TextToSpeech(appContext) { status ->
            Handler(Looper.getMainLooper()).post { onInit(created, status) }
        }
        engine = created
        ready = false
    }

    private fun onInit(source: TextToSpeech?, status: Int) {
        synchronized(lock) {
            val current = engine
            if (current == null || current !== source) return
            val failure = try {
                when {
                    status != TextToSpeech.SUCCESS -> NO_ENGINE_MESSAGE
                    !configure(current) -> NO_SPANISH_MESSAGE
                    else -> null
                }
            } catch (e: Exception) {
                Log.w(TAG, "No se pudo configurar la voz", e)
                NO_ENGINE_MESSAGE
            }
            if (failure != null) {
                Log.w(TAG, failure)
                pending.forEach { item -> item.onResult?.let { report(it, false, failure) } }
                // Se descarta el motor para reintentar tras instalar la voz
                release()
                return
            }
            ready = true
            while (pending.isNotEmpty()) {
                val item = pending.removeFirst()
                if (!speak(current, item)) item.onResult?.let { report(it, false, NO_ENGINE_MESSAGE) }
            }
        }
    }

    private fun configure(tts: TextToSpeech): Boolean {
        val regional = listOf("CO", "US", "MX").map { Locale("es", it) }
            .firstOrNull { tts.isLanguageAvailable(it) >= TextToSpeech.LANG_COUNTRY_AVAILABLE }
        if (tts.setLanguage(regional ?: Locale("es")) < TextToSpeech.LANG_AVAILABLE) return false
        preferOfflineVoice(tts)
        tts.setSpeechRate(SPEECH_RATE)
        tts.setAudioAttributes(
            AudioAttributes.Builder()
                .setUsage(AudioAttributes.USAGE_NOTIFICATION_EVENT)
                .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
                .build()
        )
        return true
    }

    /** Si el motor eligió una voz que exige red, cambia a una instalada en el teléfono. */
    private fun preferOfflineVoice(tts: TextToSpeech) {
        try {
            val selected = tts.voice ?: return
            if (!selected.isNetworkConnectionRequired) return
            tts.voices.orEmpty()
                .filter {
                    it.locale.language == "es" &&
                        !it.isNetworkConnectionRequired &&
                        TextToSpeech.Engine.KEY_FEATURE_NOT_INSTALLED !in it.features
                }
                .minByOrNull { if (it.locale.country == selected.locale.country) 0 else 1 }
                ?.let { tts.voice = it }
        } catch (_: Exception) {
            // Algunos motores fallan al listar voces; se queda la elegida por idioma
        }
    }

    private fun speak(tts: TextToSpeech, utterance: Utterance): Boolean {
        val queued = tts.speak(utterance.text, TextToSpeech.QUEUE_ADD, null, "nequipos-${++utteranceSeq}") ==
            TextToSpeech.SUCCESS
        if (queued) {
            utterance.onResult?.let {
                report(it, true, "Reproduciendo la voz. Si no se oye, sube el volumen de notificaciones.")
            }
        }
        return queued
    }

    private fun report(onResult: (Boolean, String) -> Unit, ok: Boolean, message: String) {
        Handler(Looper.getMainLooper()).post { onResult(ok, message) }
    }

    private fun release() {
        try {
            engine?.shutdown()
        } catch (_: Exception) {
        }
        engine = null
        ready = false
        pending.clear()
    }
}
