package com.nequipos.agent.data.local

import android.content.Context
import android.content.SharedPreferences
import androidx.security.crypto.EncryptedSharedPreferences
import androidx.security.crypto.MasterKey
import com.nequipos.agent.domain.model.ServerConfig
import java.security.MessageDigest
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

class SecureConfigStore(context: Context) {

    private val prefs: SharedPreferences

    init {
        val appContext = context.applicationContext
        val masterKey = MasterKey.Builder(appContext)
            .setKeyScheme(MasterKey.KeyScheme.AES256_GCM)
            .build()

        prefs = EncryptedSharedPreferences.create(
            appContext,
            "nequipos_secure_prefs",
            masterKey,
            EncryptedSharedPreferences.PrefKeyEncryptionScheme.AES256_SIV,
            EncryptedSharedPreferences.PrefValueEncryptionScheme.AES256_GCM
        )
    }

    fun getServerConfig(): ServerConfig {
        val savedAlias = prefs.getString(KEY_ACCOUNT_ALIAS, "Caja Principal")?.trim().orEmpty()
        val savedRepo = prefs.getString(KEY_GITHUB_REPO, ServerConfig.DEFAULT_GITHUB_REPO)?.trim().orEmpty()
        return ServerConfig(
            serverIp = prefs.getString(KEY_SERVER_IP, "") ?: "",
            serverPort = prefs.getInt(KEY_SERVER_PORT, 8000),
            apiToken = prefs.getString(KEY_API_TOKEN, "") ?: "",
            accountAlias = savedAlias.ifEmpty { "Caja Principal" },
            githubRepo = savedRepo.ifEmpty { ServerConfig.DEFAULT_GITHUB_REPO }
        )
    }

    fun saveServerConfig(config: ServerConfig) {
        val normalizedAlias = config.accountAlias.trim().ifEmpty { "Caja Principal" }
        val normalizedRepo = normalizeRepo(config.githubRepo).ifEmpty { ServerConfig.DEFAULT_GITHUB_REPO }
        prefs.edit()
            .putString(KEY_SERVER_IP, config.serverIp.trim())
            .putInt(KEY_SERVER_PORT, config.serverPort)
            .putString(KEY_API_TOKEN, config.apiToken.trim())
            .putString(KEY_ACCOUNT_ALIAS, normalizedAlias)
            .putString(KEY_GITHUB_REPO, normalizedRepo)
            .apply()
    }

    fun updateGithubRepoIfValid(repo: String) {
        val cleaned = normalizeRepo(repo)
        if (cleaned.isNotEmpty() && cleaned.contains("/") && !cleaned.lowercase().startsWith("tu-usuario/")) {
            prefs.edit().putString(KEY_GITHUB_REPO, cleaned).apply()
        }
    }

    fun setLastSyncStatus(status: String) {
        prefs.edit().putString(KEY_LAST_SYNC_STATUS, status).apply()
    }

    fun getLastSyncStatus(): String {
        return prefs.getString(KEY_LAST_SYNC_STATUS, "Sin sincronizaciones registradas aún") ?: ""
    }

    fun getOrCreateDeviceId(): String {
        val existing = prefs.getString(KEY_DEVICE_ID, null)
        if (!existing.isNullOrBlank()) {
            return existing
        }
        val generated = java.util.UUID.randomUUID().toString()
        prefs.edit().putString(KEY_DEVICE_ID, generated).apply()
        return generated
    }

    @Synchronized
    fun appendDiagnosticEvent(message: String) {
        val time = SimpleDateFormat("HH:mm:ss", Locale.getDefault()).format(Date())
        val existing = prefs.getString(KEY_DIAGNOSTIC_LOG, "").orEmpty()
            .split("\n")
            .filter { it.isNotBlank() }
        val updated = (listOf("[$time] $message") + existing).take(8)
        prefs.edit().putString(KEY_DIAGNOSTIC_LOG, updated.joinToString("\n")).apply()
    }

    fun getDiagnosticEvents(): String {
        val raw = prefs.getString(KEY_DIAGNOSTIC_LOG, "").orEmpty()
        return raw.ifBlank { "Aún no se han recibido eventos de Nequi / DaviPlata." }
    }

    fun hasPinConfigured(): Boolean = !prefs.getString(KEY_PIN_HASH, null).isNullOrEmpty()

    fun setPin(pin: String) {
        prefs.edit().putString(KEY_PIN_HASH, sha256(pin)).apply()
    }

    fun verifyPin(pin: String): Boolean {
        val stored = prefs.getString(KEY_PIN_HASH, null) ?: return true
        return stored == sha256(pin)
    }

    fun isAutoClearNequiEnabled(): Boolean = prefs.getBoolean(KEY_AUTO_CLEAR_NEQUI, true)

    fun setAutoClearNequiEnabled(enabled: Boolean) {
        prefs.edit().putBoolean(KEY_AUTO_CLEAR_NEQUI, enabled).apply()
    }

    fun isSmsCaptureEnabled(): Boolean = prefs.getBoolean(KEY_SMS_CAPTURE_ENABLED, false)

    fun setSmsCaptureEnabled(enabled: Boolean) {
        prefs.edit().putBoolean(KEY_SMS_CAPTURE_ENABLED, enabled).apply()
    }

    fun isPhoneVoiceEnabled(): Boolean = prefs.getBoolean(KEY_PHONE_VOICE_ENABLED, false)

    fun setPhoneVoiceEnabled(enabled: Boolean) {
        prefs.edit().putBoolean(KEY_PHONE_VOICE_ENABLED, enabled).apply()
    }

    fun isKeepAwakeWhileChargingEnabled(): Boolean = prefs.getBoolean(KEY_KEEP_AWAKE_CHARGING, true)

    fun setKeepAwakeWhileChargingEnabled(enabled: Boolean) {
        prefs.edit().putBoolean(KEY_KEEP_AWAKE_CHARGING, enabled).apply()
    }

    fun getCaptureLedger(): String = prefs.getString(KEY_CAPTURE_LEDGER, "").orEmpty()

    fun setCaptureLedger(value: String) {
        prefs.edit().putString(KEY_CAPTURE_LEDGER, value).apply()
    }

    fun getLastNequiNotifEpochMs(): Long = prefs.getLong(KEY_LAST_NEQUI_NOTIF, 0L)

    fun setLastNequiNotifEpochMs(epochMs: Long) {
        prefs.edit().putLong(KEY_LAST_NEQUI_NOTIF, epochMs).apply()
    }

    fun isNequiPushSuspectedAsleep(): Boolean = prefs.getBoolean(KEY_NEQUI_PUSH_ASLEEP, false)

    fun setNequiPushSuspectedAsleep(suspected: Boolean) {
        prefs.edit().putBoolean(KEY_NEQUI_PUSH_ASLEEP, suspected).apply()
    }

    fun getLastNequiAlertAt(key: String): Long = prefs.getLong(KEY_NEQUI_ALERT_AT_PREFIX + key, 0L)

    fun setLastNequiAlertAt(key: String, epochMs: Long) {
        prefs.edit().putLong(KEY_NEQUI_ALERT_AT_PREFIX + key, epochMs).apply()
    }

    private fun sha256(input: String): String {
        val bytes = MessageDigest.getInstance("SHA-256").digest(input.toByteArray(Charsets.UTF_8))
        return bytes.joinToString("") { "%02x".format(it) }
    }

    companion object {
        @Volatile
        private var instance: SecureConfigStore? = null

        /** Instancia compartida: abrir EncryptedSharedPreferences cuesta decenas de milisegundos. */
        fun getInstance(context: Context): SecureConfigStore =
            instance ?: synchronized(this) {
                instance ?: SecureConfigStore(context.applicationContext).also { instance = it }
            }

        private const val KEY_KEEP_AWAKE_CHARGING = "keep_awake_while_charging"
        private const val KEY_CAPTURE_LEDGER = "capture_ledger"
        private const val KEY_LAST_NEQUI_NOTIF = "last_nequi_notification_ms"
        private const val KEY_NEQUI_PUSH_ASLEEP = "nequi_push_suspected_asleep"
        private const val KEY_NEQUI_ALERT_AT_PREFIX = "nequi_alert_at_"
        private const val KEY_SERVER_IP = "server_ip"
        private const val KEY_SERVER_PORT = "server_port"
        private const val KEY_API_TOKEN = "api_token"
        private const val KEY_ACCOUNT_ALIAS = "account_alias"
        private const val KEY_GITHUB_REPO = "github_repo"
        private const val KEY_PIN_HASH = "local_pin_hash"
        private const val KEY_LAST_SYNC_STATUS = "last_sync_status"
        private const val KEY_DIAGNOSTIC_LOG = "diagnostic_log"
        private const val KEY_DEVICE_ID = "android_device_uuid"
        private const val KEY_AUTO_CLEAR_NEQUI = "auto_clear_nequi_notifications"
        private const val KEY_SMS_CAPTURE_ENABLED = "sms_capture_enabled"
        private const val KEY_PHONE_VOICE_ENABLED = "phone_voice_enabled"

        fun normalizeRepo(raw: String): String {
            return raw.trim()
                .removePrefix("https://github.com/")
                .removePrefix("http://github.com/")
                .removeSuffix(".git")
                .trim('/')
        }
    }
}
