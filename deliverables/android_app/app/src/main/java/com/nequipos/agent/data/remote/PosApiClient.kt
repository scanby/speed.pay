package com.nequipos.agent.data.remote

import com.nequipos.agent.data.local.PendingDepositEntity
import com.nequipos.agent.domain.model.ServerConfig
import okhttp3.ConnectionPool
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONException
import org.json.JSONObject
import java.util.concurrent.TimeUnit

sealed class SendResult {
    data object Success : SendResult()
    data object DuplicateIgnored : SendResult()
    data class TransientFailure(val code: Int, val message: String) : SendResult()

    /** El servidor nunca aceptará este aviso tal como está; reintentarlo no sirve. */
    data class Rejected(val code: Int, val message: String) : SendResult()

    companion object {
        fun fromHttp(code: Int, message: String): SendResult = when (code) {
            in 200..299 -> Success
            409 -> DuplicateIgnored // Idempotencia del servidor: ya registrado
            400, 413, 422 -> Rejected(code, message)
            else -> TransientFailure(code, message)
        }
    }
}

data class HealthCheckResult(
    val ok: Boolean,
    val message: String,
    val serverGithubRepo: String = ""
)

data class VerifyConnectionResult(
    val serverReachable: Boolean,
    val tokenValid: Boolean,
    val message: String,
    val serverGithubRepo: String = ""
) {
    companion object {
        fun fromHttp(code: Int, body: String): VerifyConnectionResult {
            fun reachable(message: String) = VerifyConnectionResult(true, false, message)
            return when (code) {
                200 -> {
                    val json = try {
                        JSONObject(body)
                    } catch (_: JSONException) {
                        return reachable("Respuesta inesperada: revisa que la IP y el puerto sean del servidor.")
                    }
                    VerifyConnectionResult(
                        serverReachable = true,
                        tokenValid = true,
                        message = "Teléfono vinculado con el servidor.",
                        serverGithubRepo = json.optString("github_repo", "")
                    )
                }
                401 -> reachable("Token incorrecto: escanea el QR nuevamente.")
                404 -> reachable("El servidor no permite verificar el token; actualízalo.")
                else -> reachable("No se pudo verificar el token (HTTP $code).")
            }
        }
    }
}

class PosApiClient {

    /** Comprueba servidor y token a la vez. [checkHealth] solo prueba que el servidor responde. */
    fun verifyConnection(config: ServerConfig): VerifyConnectionResult {
        if (config.serverIp.isBlank() || config.serverPort !in 1024..65535) {
            return VerifyConnectionResult(false, false, "IP o puerto inválido.")
        }
        return try {
            val request = Request.Builder()
                .url("${config.baseUrl()}/api/devices/verify")
                .addHeader("X-Api-Token", config.apiToken.trim())
                .get()
                .build()
            client.newCall(request).execute().use { response ->
                VerifyConnectionResult.fromHttp(response.code, response.body?.string().orEmpty())
            }
        } catch (e: Exception) {
            VerifyConnectionResult(
                false,
                false,
                "Sin conexión con ${config.serverIp}:${config.serverPort} (${e.message ?: "timeout"})"
            )
        }
    }

    fun sendDeposit(config: ServerConfig, deposit: PendingDepositEntity): SendResult {
        if (!config.isConfigured) {
            return SendResult.TransientFailure(0, "Servidor no configurado.")
        }

        val jsonBody = JSONObject().apply {
            put("account_alias", deposit.accountAlias)
            put("sender_name", deposit.senderName.take(MAX_SENDER_CHARS))
            put("amount_cop", deposit.amountCop)
            put("raw_notification", deposit.rawNotification.take(MAX_RAW_CHARS))
            put("captured_at", deposit.capturedAtIso)
            put("source", deposit.source)
            put("provider", deposit.provider)
        }.toString()

        val request = Request.Builder()
            .url("${config.baseUrl()}/api/deposits/ingest")
            .addHeader("X-Api-Token", config.apiToken)
            .addHeader("Content-Type", "application/json")
            .post(jsonBody.toRequestBody("application/json; charset=utf-8".toMediaType()))
            .build()

        return try {
            client.newCall(request).execute().use { response ->
                SendResult.fromHttp(response.code, response.message)
            }
        } catch (e: Exception) {
            SendResult.TransientFailure(-1, e.message ?: "Error de red LAN")
        }
    }

    fun checkHealth(config: ServerConfig): HealthCheckResult {
        if (config.serverIp.isBlank() || config.serverPort !in 1024..65535) {
            return HealthCheckResult(false, "IP o puerto inválido.")
        }
        val request = Request.Builder()
            .url("${config.baseUrl()}/api/health")
            .get()
            .build()

        return try {
            client.newCall(request).execute().use { response ->
                if (response.isSuccessful) {
                    val body = response.body?.string().orEmpty()
                    val json = JSONObject(body)
                    val version = json.optString("app_version", json.optString("version", "N/A"))
                    val repo = json.optString("github_repo", "")
                    HealthCheckResult(
                        ok = true,
                        message = "Conectado al servidor LAN (v$version · HTTP ${response.code})",
                        serverGithubRepo = repo
                    )
                } else {
                    HealthCheckResult(false, "Servidor respondió HTTP ${response.code}")
                }
            }
        } catch (e: Exception) {
            HealthCheckResult(
                false,
                "Sin conexión con ${config.serverIp}:${config.serverPort} (${e.message ?: "timeout"})"
            )
        }
    }

    fun sendHeartbeat(
        config: ServerConfig,
        deviceId: String,
        deviceModel: String,
        appVersion: String,
        listenerEnabled: Boolean,
        listenerConnected: Boolean,
        batteryUnrestricted: Boolean,
        pendingQueueCount: Int,
        lastEventText: String = "",
        smsCaptureEnabled: Boolean = false,
        smsPermissionGranted: Boolean = false,
        nequiInstalled: Boolean? = null,
        nequiEnabled: Boolean? = null,
        nequiForceStopped: Boolean? = null,
        nequiBatteryUnrestricted: Boolean? = null,
        powerSaveMode: Boolean? = null,
        dataSaverEnabled: Boolean? = null,
        isCharging: Boolean? = null,
        nequiPushSuspectedAsleep: Boolean? = null,
        lastNequiNotificationAt: String? = null
    ): Boolean {
        if (!config.isConfigured) return false

        val payload = JSONObject().apply {
            put("device_id", deviceId)
            put("device_model", deviceModel)
            put("account_alias", config.accountAlias)
            put("app_version", appVersion)
            put("listener_enabled", listenerEnabled)
            put("listener_connected", listenerConnected)
            put("battery_unrestricted", batteryUnrestricted)
            put("pending_queue_count", pendingQueueCount)
            put("last_event_text", lastEventText)
            put("sms_capture_enabled", smsCaptureEnabled)
            put("sms_permission_granted", smsPermissionGranted)
            // putOpt omite la clave cuando el valor es null
            putOpt("nequi_installed", nequiInstalled)
            putOpt("nequi_enabled", nequiEnabled)
            putOpt("nequi_force_stopped", nequiForceStopped)
            putOpt("nequi_battery_unrestricted", nequiBatteryUnrestricted)
            putOpt("power_save_mode", powerSaveMode)
            putOpt("data_saver_enabled", dataSaverEnabled)
            putOpt("is_charging", isCharging)
            putOpt("nequi_push_suspected_asleep", nequiPushSuspectedAsleep)
            putOpt("last_nequi_notification_at", lastNequiNotificationAt)
        }.toString()

        val request = Request.Builder()
            .url("${config.baseUrl()}/api/devices/heartbeat")
            .addHeader("X-Api-Token", config.apiToken)
            .addHeader("Content-Type", "application/json")
            .post(payload.toRequestBody("application/json; charset=utf-8".toMediaType()))
            .build()

        return try {
            client.newCall(request).execute().use { response -> response.isSuccessful }
        } catch (_: Exception) {
            false
        }
    }

    private companion object {
        // Compartido para reutilizar la conexión TCP con el servidor entre pagos y latidos
        val client: OkHttpClient by lazy {
            OkHttpClient.Builder()
                .connectionPool(ConnectionPool(5, 2, TimeUnit.MINUTES))
                .retryOnConnectionFailure(true)
                .connectTimeout(3, TimeUnit.SECONDS)
                .readTimeout(5, TimeUnit.SECONDS)
                .writeTimeout(5, TimeUnit.SECONDS)
                .build()
        }

        // Límites de DepositIngestIn en el servidor
        const val MAX_SENDER_CHARS = 160
        const val MAX_RAW_CHARS = 1000
    }
}
