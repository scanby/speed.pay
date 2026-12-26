package com.nequipos.agent.domain.parser

import com.nequipos.agent.domain.model.ParsedNequiDeposit
import java.math.BigDecimal

object NequiNotificationParser {

    const val NEQUI_PACKAGE_NAME = "com.nequi.MobileApp"

    // Único número desde el que Nequi envía SMS. El texto del mensaje no prueba nada:
    // cualquiera puede escribir "Nequi: recibiste..." desde su propio celular.
    private const val OFFICIAL_NEQUI_SMS_SENDER = "85954"

    const val PROVIDER_NEQUI = "NEQUI"
    const val PROVIDER_DAVIPLATA = "DAVIPLATA"
    const val DAVIPLATA_PACKAGE_NAME = "com.davivienda.daviplataapp"

    /** Códigos cortos oficiales publicados en daviplata.com. */
    val OFFICIAL_DAVIPLATA_SMS_SENDERS = setOf("85888", "87718", "89899")

    private val SMISHING_MARKERS = listOf(
        "http://", "https://", "www.", "bit.ly", "haz clic", "ingresa aqui", "ingresa aquí",
        "retenida", "retenido", "aceptar"
    )

    fun isDaviplataPackage(packageName: String?): Boolean {
        val pkg = packageName?.trim()?.lowercase() ?: return false
        return pkg == DAVIPLATA_PACKAGE_NAME || pkg.startsWith("com.davivienda.daviplata")
    }

    fun isSupportedPaymentPackage(packageName: String?): Boolean =
        isNequiPackage(packageName) || isDaviplataPackage(packageName)

    fun detectProviderFromPackage(packageName: String?): String =
        if (isDaviplataPackage(packageName)) PROVIDER_DAVIPLATA else PROVIDER_NEQUI

    fun isOfficialDaviplataSms(senderAddress: String?, body: String): Boolean {
        if (senderAddress?.trim() !in OFFICIAL_DAVIPLATA_SMS_SENDERS) return false
        val lower = body.lowercase()
        return lower.contains("daviplata") && SMISHING_MARKERS.none { lower.contains(it) }
    }

    fun providerDisplayName(provider: String): String =
        if (provider == PROVIDER_DAVIPLATA) "DaviPlata" else "Nequi"

    private fun genericSender(provider: String) = "Cliente ${providerDisplayName(provider)}"

    fun isNequiPackage(packageName: String?): Boolean {
        val pkg = packageName?.trim()?.lowercase() ?: return false
        if (pkg == "com.nequipos.agent") return false
        return pkg == NEQUI_PACKAGE_NAME.lowercase() ||
            pkg.startsWith("com.nequi") ||
            pkg.startsWith("co.com.nequi")
    }

    fun isOfficialNequiSms(senderAddress: String?, body: String): Boolean {
        return body.isNotBlank() && senderAddress?.trim() == OFFICIAL_NEQUI_SMS_SENDER
    }

    private val DECORATIVE_TITLE_PREFIX = Regex(
        pattern = """^(?:nequi|info\s*daviplata|daviplata|¡?\s*plata\s+nueva\s*!?|¡?\s*lleg[oó]\s+plata\s*!?|¡?\s*qu[eé]\s+chimba\s*!?|¡?\s*nuevo\s+ingreso\s*!?|pago\s+recibido|transferencia\s+recibida|recibiste\s+plata|[^\p{L}\p{N}$]+)+\s*""",
        options = setOf(RegexOption.IGNORE_CASE)
    )

    private const val OPTIONAL_FILLER =
        """(?:\s+(?:plata|dinero|un\s+env[ií]o|un\s+pago|una\s+transferencia|transferencia|pago|con\s+qr|por\s+qr|qr|a\s+tu\s+nequi|en\s+tu\s+nequi|por|de))*"""

    // 1) Verbo de ingreso + monto + "de <remitente>"
    private val PATTERN_VERB_AMOUNT_SENDER = Regex(
        pattern = """(?:recibiste|te\s+enviaron|te\s+transfirieron|te\s+lleg[oó]|lleg[oó]|pago\s+recibido|transferencia\s+recibida|nuevo\s+ingreso|ingreso)$OPTIONAL_FILLER\s*(?:\$|COP)?\s*(\d[\d.,]*)\s*(?:con\s+qr\s+|por\s+qr\s+)?(?:de|por\s+parte\s+de)\s+([A-Za-zÁÉÍÓÚÜÑáéíóúüñ0-9\s.'-]+?)(?:\s+(?:en|a)\s+(?:tu|su)\s+(?:nequi|daviplata)|[.!,\n]|$)""",
        options = setOf(RegexOption.IGNORE_CASE)
    )

    // 2) Verbo de ingreso + "de <remitente>" + "por $<monto>" (ej. "Te llegó plata de Carlos por $45.000")
    private val PATTERN_VERB_SENDER_AMOUNT = Regex(
        pattern = """(?:recibiste|te\s+lleg[oó]|lleg[oó]|te\s+enviaron|pago\s+recibido|transferencia\s+recibida)$OPTIONAL_FILLER\s+(?:de|por\s+parte\s+de)\s+([A-Za-zÁÉÍÓÚÜÑáéíóúüñ0-9\s.'-]+?)\s+(?:por|de)\s+(?:\$|COP)?\s*(\d[\d.,]*)""",
        options = setOf(RegexOption.IGNORE_CASE)
    )

    // 3) "<remitente> te envió / te transfirió $<monto>" (muy común en Nequi)
    private val PATTERN_SENDER_SENT_AMOUNT = Regex(
        pattern = """^([A-Za-zÁÉÍÓÚÜÑáéíóúüñ][A-Za-zÁÉÍÓÚÜÑáéíóúüñ0-9\s.'-]{1,50}?)\s+te\s+(?:envi[oó]|transfiri[oó])$OPTIONAL_FILLER\s*(?:\$|COP)?\s*(\d[\d.,]*)""",
        options = setOf(RegexOption.IGNORE_CASE)
    )

    // 4) Respaldo sin remitente explícito (ej. "Recibiste un pago con QR de $32.000")
    private val PATTERN_INCOME_AMOUNT_ONLY = Regex(
        pattern = """(?:recibiste|te\s+enviaron|te\s+transfirieron|te\s+lleg[oó]|lleg[oó]\s+plata|pago\s+recibido|pago\s+con\s+qr|transferencia\s+recibida|nuevo\s+ingreso|ingreso)$OPTIONAL_FILLER\s*(?:\$|COP)?\s*(\d[\d.,]+)""",
        options = setOf(RegexOption.IGNORE_CASE)
    )

    // 5) Patrones específicos de SMS Nequi Negocios / QR / Llaves
    private val PATTERN_SMS_PAID = Regex(
        pattern = """(?:te\s+pagaron|recibiste\s+(?:un\s+)?pago|pago\s+(?:qr|recibido|exitoso|por\s+llave)|venta\s+por|abono\s+de|nuevo\s+pago|pag[oó]\s+tu\s+qr)$OPTIONAL_FILLER\s*(?:por|de|por\s+valor\s+de)?\s*(?:\$|COP)?\s*(\d[\d.,]+)""",
        options = setOf(RegexOption.IGNORE_CASE)
    )

    // Formatos propios de DaviPlata; solo se prueban con ese proveedor para no alterar Nequi.
    private val PATTERN_DAVIPLATA_SENDER_PASSED = Regex(
        pattern = """^([A-Za-zÁÉÍÓÚÜÑáéíóúüñ][A-Za-zÁÉÍÓÚÜÑáéíóúüñ0-9\s.'-]{1,50}?)\s+te\s+pas[oó](?:\s+(?:plata|dinero))?\s*(?:\$|COP)?\s*(\d[\d.,]*)""",
        options = setOf(RegexOption.IGNORE_CASE)
    )

    private val PATTERN_DAVIPLATA_INCOME = Regex(
        pattern = """(?:te\s+pasaron|(?:le|te)\s+(?:han\s+abonado|abonaron)|abono\s+a\s+(?:tu|su)\s+daviplata|ha\s+recibido\s+una\s+transferencia(?:\s+por\s+transfiya)?)(?:\s+(?:plata|dinero|por\s+valor\s+de|por|de))*\s*(?:\$|COP)?\s*(\d[\d.,]*)""",
        options = setOf(RegexOption.IGNORE_CASE)
    )

    private val NEGATIVE_KEYWORDS = listOf(
        "enviaste",
        "pagaste",
        "retiraste",
        "sacaste",
        "compraste",
        "recargaste",
        "débito",
        "debito",
        "transferencia rechazada",
        "código de verificación",
        "codigo de verificacion",
        "clave dinámica",
        "clave dinamica",
        "no la compartas",
        "tu clave es",
        "recuerda pagar",
        "paga tu",
        "pasaste",
        "transferiste",
        "sacar plata",
        "codigo para sacar",
        "código para sacar",
        "http://",
        "https://",
        "www.",
        "bit.ly",
        "haz clic",
        "ingresa aqui",
        "ingresa aquí",
        "retenida",
        "retenido"
    )

    fun parse(
        title: String,
        body: String,
        capturedAtEpochMs: Long,
        provider: String = PROVIDER_NEQUI
    ): ParsedNequiDeposit? {
        val cleanTitle = title.trim()
        val cleanBody = body.trim()
        val combined = listOf(cleanTitle, cleanBody)
            .filter { it.isNotEmpty() }
            .joinToString(" ")
            .replace(Regex("\\s+"), " ")
            .trim()

        if (combined.isEmpty()) return null

        val lower = combined.lowercase()
        if (NEGATIVE_KEYWORDS.any { lower.contains(it) }) {
            return null
        }

        val candidates = listOf(
            cleanBody.replace(Regex("\\s+"), " ").trim(),
            combined,
            stripDecorativePrefixes(combined)
        ).filter { it.isNotEmpty() }.distinct()

        fun deposit(rawAmount: String, sender: String): ParsedNequiDeposit? {
            val amount = normalizeColombianAmount(rawAmount)
            if (amount == null || amount <= BigDecimal.ZERO) return null
            return ParsedNequiDeposit(amount, sender, combined, capturedAtEpochMs, provider)
        }

        if (provider == PROVIDER_DAVIPLATA) {
            for (text in candidates) {
                PATTERN_DAVIPLATA_SENDER_PASSED.find(stripDecorativePrefixes(text))?.let { match ->
                    deposit(match.groupValues[2], cleanSender(match.groupValues[1], provider))?.let { return it }
                }
            }
        }

        for (text in candidates) {
            PATTERN_VERB_AMOUNT_SENDER.find(text)?.let { match ->
                deposit(match.groupValues[1], cleanSender(match.groupValues[2], provider))?.let { return it }
            }

            PATTERN_VERB_SENDER_AMOUNT.find(text)?.let { match ->
                deposit(match.groupValues[2], cleanSender(match.groupValues[1], provider))?.let { return it }
            }

            val strippedForSender = stripDecorativePrefixes(text)
            PATTERN_SENDER_SENT_AMOUNT.find(strippedForSender)?.let { match ->
                val rawSender = match.groupValues[1].trim()
                val senderLower = rawSender.lowercase()
                if (!senderLower.startsWith("te ") && !senderLower.startsWith("alguien ")) {
                    deposit(match.groupValues[2], cleanSender(rawSender, provider))?.let { return it }
                }
            }
        }

        for (text in candidates) {
            PATTERN_INCOME_AMOUNT_ONLY.find(text)?.let { match ->
                deposit(match.groupValues[1], genericSender(provider))?.let { return it }
            }
            if (provider == PROVIDER_DAVIPLATA) {
                PATTERN_DAVIPLATA_INCOME.find(text)?.let { match ->
                    deposit(match.groupValues[1], genericSender(provider))?.let { return it }
                }
            }
        }

        return null
    }

    fun parseSms(senderAddress: String?, body: String, capturedAtEpochMs: Long): ParsedNequiDeposit? {
        val cleanBody = body.replace(Regex("\\s+"), " ").trim()
        if (cleanBody.isEmpty()) return null
        val provider = when {
            isOfficialNequiSms(senderAddress, cleanBody) -> PROVIDER_NEQUI
            isOfficialDaviplataSms(senderAddress, cleanBody) -> PROVIDER_DAVIPLATA
            else -> return null
        }
        val qrLabel = if (provider == PROVIDER_DAVIPLATA) "Cliente DaviPlata QR/SMS" else "Cliente QR/SMS"

        val lower = cleanBody.lowercase()
        if (NEGATIVE_KEYWORDS.any { lower.contains(it) }) {
            return null
        }

        // Reutiliza las reglas principales (captura monto + remitente si el SMS lo trae)
        parse(providerDisplayName(provider), cleanBody, capturedAtEpochMs, provider)?.let { parsed ->
            val smsSender = if (parsed.senderName == genericSender(provider) && lower.contains("qr")) {
                qrLabel
            } else {
                parsed.senderName
            }
            return parsed.copy(senderName = smsSender, rawNotification = cleanBody)
        }

        PATTERN_SMS_PAID.find(cleanBody)?.let { match ->
            val amount = normalizeColombianAmount(match.groupValues[1])
            if (amount != null && amount > BigDecimal.ZERO) {
                val genericLabel = if (lower.contains("qr")) qrLabel else genericSender(provider)
                return ParsedNequiDeposit(
                    amountCop = amount,
                    senderName = genericLabel,
                    rawNotification = cleanBody,
                    capturedAtEpochMs = capturedAtEpochMs,
                    provider = provider
                )
            }
        }

        return null
    }

    private fun stripDecorativePrefixes(input: String): String {
        var current = input.trim()
        repeat(4) {
            val next = DECORATIVE_TITLE_PREFIX.replaceFirst(current, "").trim()
            if (next == current) return current
            current = next
        }
        return current
    }

    private fun cleanSender(raw: String, provider: String): String {
        val trimmed = raw.trim().trimEnd('.', ',', '!', ';', ':')
        return trimmed.ifEmpty { genericSender(provider) }
    }

    /**
     * Normaliza formatos monetarios colombianos:
     * "45.000" -> 45000
     * "120.500,50" -> 120500.50
     * "1,250,000" -> 1250000
     * "45,000.00" -> 45000.00 (el último separador es el decimal)
     */
    internal fun normalizeColombianAmount(raw: String): BigDecimal? {
        var cleaned = raw.trim()
            .replace(" ", "")
            .trimEnd('.', ',')
        if (cleaned.isEmpty()) return null

        if (cleaned.contains(".") && cleaned.contains(",")) {
            cleaned = if (cleaned.lastIndexOf(',') > cleaned.lastIndexOf('.')) {
                cleaned.replace(".", "").replace(",", ".")
            } else {
                cleaned.replace(",", "")
            }
        } else if (cleaned.contains(",")) {
            val parts = cleaned.split(",")
            cleaned = if (parts.last().length == 2) {
                cleaned.replace(",", ".")
            } else {
                cleaned.replace(",", "")
            }
        } else if (cleaned.contains(".")) {
            val parts = cleaned.split(".")
            cleaned = if (parts.last().length == 3) {
                cleaned.replace(".", "")
            } else {
                cleaned
            }
        }

        return cleaned.toBigDecimalOrNull()
    }
}
