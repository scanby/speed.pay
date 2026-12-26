package com.nequipos.agent.power

import android.content.Context
import android.content.Intent
import android.content.pm.ApplicationInfo
import android.content.pm.PackageManager
import android.net.ConnectivityManager
import android.net.Uri
import android.os.PowerManager
import android.provider.Settings
import com.nequipos.agent.data.local.SecureConfigStore
import com.nequipos.agent.service.NequiNotificationListenerService

enum class HealthSeverity { OPTIMAL, WARNING, CRITICAL, UNKNOWN }

data class NequiHealthStatus(
    val installed: Boolean,
    val packageName: String?,
    val enabled: Boolean,
    val forceStopped: Boolean,
    /** null cuando Android no permite consultarlo. */
    val batteryUnrestricted: Boolean?,
    val powerSaveMode: Boolean,
    val dataSaverEnabled: Boolean,
    val isCharging: Boolean,
    val pushSuspectedAsleep: Boolean,
    /** 0 si nunca se ha visto una notificación de Nequi. */
    val lastNequiNotifEpochMs: Long,
    /** null sin enlace con el lector de notificaciones. */
    val activeNotifCount: Int?,
    val warnings: List<String>,
    val severity: HealthSeverity,
    val daviplataInstalled: Boolean = false,
    val daviplataForceStopped: Boolean = false,
    /** null sin DaviPlata o cuando Android no permite consultarlo. */
    val daviplataBatteryUnrestricted: Boolean? = null
)

data class NequiAlert(val key: String, val title: String, val text: String)

data class ForegroundStatusText(val title: String, val text: String)

object NequiHealthMonitor {

    val KNOWN_PACKAGES = listOf(
        "com.nequi.MobileApp",
        "com.nequi.MobileApps",
        "com.nequi.negocios",
        "co.com.nequi"
    )

    val KNOWN_DAVIPLATA_PACKAGES = listOf("com.davivienda.daviplataapp")

    const val NOTIF_SATURATION_THRESHOLD = 20
    const val ALERT_THROTTLE_MS = 30 * 60_000L

    /** Margen antes del SMS en el que un push todavía cuenta como el del mismo pago. */
    const val PUSH_LOOKBACK_MS = 60_000L

    fun inspect(context: Context): NequiHealthStatus {
        val appCtx = context.applicationContext
        val store = SecureConfigStore.getInstance(appCtx)
        val app = findNequiApp(appCtx)
        val daviplata = findApp(appCtx, KNOWN_DAVIPLATA_PACKAGES)
        val power = appCtx.getSystemService(PowerManager::class.java)
        val connectivity = appCtx.getSystemService(ConnectivityManager::class.java)

        val installed = app != null
        val enabled = app?.enabled == true
        val forceStopped = app != null && (app.flags and ApplicationInfo.FLAG_STOPPED) != 0
        fun isExempt(info: ApplicationInfo): Boolean? = try {
            power?.isIgnoringBatteryOptimizations(info.packageName)
        } catch (_: SecurityException) {
            null
        }
        val batteryUnrestricted = app?.let(::isExempt)
        val daviplataStopped = daviplata != null && (daviplata.flags and ApplicationInfo.FLAG_STOPPED) != 0
        val daviplataBattery = daviplata?.let(::isExempt)
        val powerSaveMode = power?.isPowerSaveMode == true
        val dataSaver = connectivity?.restrictBackgroundStatus ==
            ConnectivityManager.RESTRICT_BACKGROUND_STATUS_ENABLED
        val pushAsleep = store.isNequiPushSuspectedAsleep()
        val activeCount = NequiNotificationListenerService.getActiveNequiNotificationCount()

        val (severity, warnings) = computeSeverityAndWarnings(
            installed = installed,
            enabled = enabled,
            forceStopped = forceStopped,
            batteryUnrestricted = batteryUnrestricted,
            powerSaveMode = powerSaveMode,
            dataSaverEnabled = dataSaver,
            pushSuspectedAsleep = pushAsleep,
            activeNotifCount = activeCount,
            daviplataInstalled = daviplata != null,
            daviplataForceStopped = daviplataStopped,
            daviplataBatteryUnrestricted = daviplataBattery
        )
        return NequiHealthStatus(
            installed = installed,
            packageName = app?.packageName,
            enabled = enabled,
            forceStopped = forceStopped,
            batteryUnrestricted = batteryUnrestricted,
            powerSaveMode = powerSaveMode,
            dataSaverEnabled = dataSaver,
            isCharging = isPluggedIn(appCtx),
            pushSuspectedAsleep = pushAsleep,
            lastNequiNotifEpochMs = store.getLastNequiNotifEpochMs(),
            activeNotifCount = activeCount,
            warnings = warnings,
            severity = severity,
            daviplataInstalled = daviplata != null,
            daviplataForceStopped = daviplataStopped,
            daviplataBatteryUnrestricted = daviplataBattery
        )
    }

    /** Null si Nequi no está instalado o no se puede abrir (por ejemplo, deshabilitado). */
    fun buildOpenNequiIntent(context: Context): Intent? {
        val app = findNequiApp(context.applicationContext) ?: return null
        return context.packageManager.getLaunchIntentForPackage(app.packageName)
            ?.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
    }

    /** Ajustes de la app Nequi; la lista general de apps si no está instalada. */
    fun buildNequiAppSettingsIntent(context: Context): Intent =
        appSettingsIntent(findNequiApp(context.applicationContext))

    private fun appSettingsIntent(app: ApplicationInfo?): Intent {
        val intent = if (app != null) {
            Intent(
                Settings.ACTION_APPLICATION_DETAILS_SETTINGS,
                Uri.fromParts("package", app.packageName, null)
            )
        } else {
            Intent(Settings.ACTION_APPLICATION_SETTINGS)
        }
        return intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
    }

    /** Null si DaviPlata no está instalado o no se puede abrir. */
    fun buildOpenDaviplataIntent(context: Context): Intent? {
        val app = findApp(context.applicationContext, KNOWN_DAVIPLATA_PACKAGES) ?: return null
        return context.packageManager.getLaunchIntentForPackage(app.packageName)
            ?.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
    }

    /** Ajustes de la app DaviPlata; la lista general de apps si no está instalada. */
    fun buildDaviplataAppSettingsIntent(context: Context): Intent =
        appSettingsIntent(findApp(context.applicationContext, KNOWN_DAVIPLATA_PACKAGES))

    /** La primera app Nequi habilitada; si todas están deshabilitadas, la primera instalada. */
    private fun findNequiApp(context: Context): ApplicationInfo? = findApp(context, KNOWN_PACKAGES)

    private fun findApp(context: Context, packages: List<String>): ApplicationInfo? {
        val installed = packages.mapNotNull { pkg ->
            try {
                context.packageManager.getApplicationInfo(pkg, 0)
            } catch (_: PackageManager.NameNotFoundException) {
                null
            }
        }
        return installed.firstOrNull { it.enabled } ?: installed.firstOrNull()
    }

    fun computeSeverityAndWarnings(
        installed: Boolean,
        enabled: Boolean,
        forceStopped: Boolean,
        batteryUnrestricted: Boolean?,
        powerSaveMode: Boolean,
        dataSaverEnabled: Boolean,
        pushSuspectedAsleep: Boolean,
        activeNotifCount: Int?,
        daviplataInstalled: Boolean = false,
        daviplataForceStopped: Boolean = false,
        daviplataBatteryUnrestricted: Boolean? = null
    ): Pair<HealthSeverity, List<String>> {
        val critical = mutableListOf<String>()
        val minor = mutableListOf<String>()

        // Un comercio que solo usa DaviPlata no tiene por qué instalar Nequi
        if (!installed && !daviplataInstalled) minor += "No se detectó la app de Nequi en este teléfono."
        if (installed && !enabled) critical += "Nequi está deshabilitado."
        if (installed && forceStopped) critical += "Nequi está detenido: ábrelo para que vuelva a enviar avisos."
        if (pushSuspectedAsleep) critical += "Llegó un SMS de pago sin aviso de Nequi: puede estar suspendido."
        if (installed && batteryUnrestricted == false) minor += "Nequi tiene la batería restringida."
        if (daviplataInstalled && daviplataForceStopped) {
            minor += "DaviPlata está detenido: ábrelo para que vuelva a enviar avisos."
        }
        if (daviplataInstalled && daviplataBatteryUnrestricted == false) {
            minor += "DaviPlata tiene la batería restringida."
        }
        if (powerSaveMode) minor += "El ahorro de batería está activo."
        if (dataSaverEnabled) minor += "El ahorro de datos está activo."
        if (activeNotifCount != null && activeNotifCount >= NOTIF_SATURATION_THRESHOLD) {
            minor += "Hay $activeNotifCount avisos de Nequi acumulados: bórralos para no perder los nuevos."
        }

        val severity = when {
            critical.isNotEmpty() -> HealthSeverity.CRITICAL
            !installed && !daviplataInstalled -> HealthSeverity.UNKNOWN
            minor.isNotEmpty() -> HealthSeverity.WARNING
            installed && batteryUnrestricted == null -> HealthSeverity.UNKNOWN
            !installed && daviplataBatteryUnrestricted == null -> HealthSeverity.UNKNOWN
            else -> HealthSeverity.OPTIMAL
        }
        return severity to (critical + minor)
    }

    /** Problemas que merecen una alerta proactiva, con la clave que limita su repetición. */
    fun activeAlerts(status: NequiHealthStatus): List<NequiAlert> = buildList {
        if (status.installed && !status.enabled) {
            add(NequiAlert("nequi_disabled", "Nequi está deshabilitado", "Actívalo para recibir avisos de pagos."))
        }
        if (status.installed && status.enabled && status.forceStopped) {
            add(NequiAlert("nequi_stopped", "Nequi está detenido", "Ábrelo para que vuelva a enviar avisos de pagos."))
        }
        if (status.pushSuspectedAsleep) {
            add(
                NequiAlert(
                    "push_asleep",
                    "Nequi no envió el aviso de un pago",
                    "Llegó el SMS pero no la notificación. Abre Nequi y revisa que no esté suspendido."
                )
            )
        }
        if (status.installed && status.batteryUnrestricted == false) {
            add(NequiAlert("nequi_battery", "Batería de Nequi restringida", "Ponla «Sin restricciones» para no perder avisos."))
        }
        if (status.powerSaveMode) {
            add(NequiAlert("power_save", "Ahorro de batería activo", "Desactívalo: puede retrasar los avisos de pagos."))
        }
        if (status.dataSaverEnabled) {
            add(NequiAlert("data_saver", "Ahorro de datos activo", "Desactívalo: puede bloquear los avisos de pagos."))
        }
    }

    fun shouldAlert(lastAlertAtMs: Long, nowMs: Long): Boolean =
        lastAlertAtMs <= 0L || nowMs < lastAlertAtMs || nowMs - lastAlertAtMs >= ALERT_THROTTLE_MS

    /** True si no hubo push de Nequi desde poco antes del SMS oficial. */
    fun isPushMissing(lastNequiNotifEpochMs: Long, smsReceivedAtMs: Long): Boolean =
        lastNequiNotifEpochMs < smsReceivedAtMs - PUSH_LOOKBACK_MS

    /** Texto de la notificación persistente. Solo dice «escuchando» si de verdad escucha. */
    fun foregroundStatusText(
        listenerEnabled: Boolean,
        listenerConnected: Boolean,
        status: NequiHealthStatus?,
        serverConfigured: Boolean,
        pendingCount: Int
    ): ForegroundStatusText {
        val queue = if (pendingCount > 0) " $pendingCount pago(s) en cola por enviar." else ""
        fun text(title: String, body: String) = ForegroundStatusText(title, body + queue)

        return when {
            !listenerEnabled -> text(
                "NequiPay POS sin permiso de notificaciones",
                "No está leyendo pagos. Activa el acceso a notificaciones."
            )
            !listenerConnected -> text(
                "NequiPay POS con el lector desconectado",
                "No está leyendo pagos. Abre la app para reconectarlo."
            )
            status != null && status.installed && !status.enabled ->
                text("Nequi está deshabilitado", "No llegarán avisos de pagos.")
            status != null && status.installed && status.forceStopped ->
                text("Nequi está detenido", "Abre Nequi para que vuelva a enviar avisos.")
            status?.pushSuspectedAsleep == true ->
                text("Nequi no está enviando avisos", "Abre Nequi y revisa que no esté suspendido.")
            status != null && !status.installed && !status.daviplataInstalled ->
                text("NequiPay POS activo", "No se detectó la app de Nequi en este teléfono.")
            !serverConfigured ->
                text("NequiPay POS escuchando pagos", "Falta configurar el servidor.")
            pendingCount > 0 -> ForegroundStatusText("NequiPay POS escuchando pagos", queue.trim())
            else -> ForegroundStatusText(
                "NequiPay POS escuchando pagos",
                status?.warnings?.firstOrNull() ?: "Sincronización LAN y monitoreo activos en segundo plano"
            )
        }
    }
}
