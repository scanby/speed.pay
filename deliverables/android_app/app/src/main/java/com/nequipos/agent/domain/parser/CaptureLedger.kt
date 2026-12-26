package com.nequipos.agent.domain.parser

/**
 * Memoria persistente de notificaciones ya capturadas. [RepostFilter] se pierde al morir el
 * proceso; sin esto, al reconectar se reenviaría un aviso que Nequi actualizó (cambia su hora
 * de publicación y el servidor ya no lo reconoce como el mismo).
 */
class CaptureLedger(
    private val load: () -> String,
    private val save: (String) -> Unit,
    private val capacity: Int = 128
) {
    @Synchronized
    fun contains(id: String): Boolean = id in load().split('\n')

    @Synchronized
    fun record(id: String) {
        val entries = load().split('\n').filter { it.isNotEmpty() && it != id }
        save((entries + id).takeLast(capacity).joinToString("\n"))
    }

    companion object {
        /** Null si la notificación no trae hora propia: no hay cómo distinguirla de otra igual. */
        fun idFor(key: String, whenMs: Long, text: String): String? =
            if (whenMs > 0L) "$key|$whenMs|${text.hashCode()}" else null
    }
}
