package com.nequipos.agent.domain.parser

/**
 * Android vuelve a entregar una notificación cuando la app la actualiza sin cambiarla.
 * Reconoce esa repetición por la identidad de la notificación, no por el monto:
 * dos clientes que pagan lo mismo generan avisos distintos y ambos deben contar.
 */
class RepostFilter(private val windowMs: Long = 3_000L) {

    private data class Seen(val text: String, val whenMs: Long, val postTimeMs: Long)

    private val lastByKey = object : LinkedHashMap<String, Seen>() {
        override fun removeEldestEntry(eldest: MutableMap.MutableEntry<String, Seen>?): Boolean = size > 64
    }

    @Synchronized
    fun isRepost(key: String, text: String, whenMs: Long, postTimeMs: Long): Boolean {
        val previous = lastByKey[key]
        if (previous != null && previous.text == text) {
            val sameEvent = whenMs > 0L && whenMs == previous.whenMs
            if (sameEvent || postTimeMs - previous.postTimeMs in 0..windowMs) return true
        }
        lastByKey[key] = Seen(text, whenMs, postTimeMs)
        return false
    }
}
