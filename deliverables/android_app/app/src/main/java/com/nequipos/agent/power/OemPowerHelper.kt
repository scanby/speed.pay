package com.nequipos.agent.power

import android.app.ActivityManager
import android.app.AlarmManager
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.net.ConnectivityManager
import android.net.Uri
import android.os.BatteryManager
import android.os.Build
import android.os.PowerManager
import android.provider.Settings
import com.nequipos.agent.data.local.SecureConfigStore
import com.nequipos.agent.service.NequiNotificationListenerService

data class PowerDiagnostics(
    val batteryUnrestricted: Boolean,
    val powerSaveMode: Boolean,
    val isCharging: Boolean,
    val backgroundRestricted: Boolean,
    val exactAlarmAllowed: Boolean,
    val listenerEnabled: Boolean,
    val listenerConnected: Boolean,
    val manufacturer: String,
    val keepAwakeWhileCharging: Boolean,
    val dataSaverEnabled: Boolean
)

/** Conectado a corriente, aunque la batería ya esté llena. */
internal fun isPluggedIn(context: Context): Boolean {
    val battery = context.applicationContext.registerReceiver(null, IntentFilter(Intent.ACTION_BATTERY_CHANGED))
    return (battery?.getIntExtra(BatteryManager.EXTRA_PLUGGED, 0) ?: 0) != 0
}

internal fun canScheduleExactAlarmsCompat(context: Context): Boolean {
    if (Build.VERSION.SDK_INT < Build.VERSION_CODES.S) return true
    return context.getSystemService(AlarmManager::class.java)?.canScheduleExactAlarms() == true
}

object OemPowerHelper {

    private enum class Oem(
        val displayName: String,
        val aliases: List<String>,
        val steps: List<String>,
        val autostartScreens: List<Pair<String, String>>
    ) {
        XIAOMI(
            "Xiaomi / Redmi / POCO",
            listOf("xiaomi", "redmi", "poco"),
            listOf(
                "Activa «Inicio automático» para NequiPay POS y también para Nequi (y DaviPlata si la usas).",
                "En «Ahorro de batería» de cada app (NequiPay POS y Nequi) elige «Sin restricciones».",
                "En la vista de apps recientes, fija NequiPay POS y Nequi con el candado."
            ),
            listOf("com.miui.securitycenter" to "com.miui.permcenter.autostart.AutoStartManagementActivity")
        ),
        SAMSUNG(
            "Samsung",
            listOf("samsung"),
            listOf(
                "En Batería de cada app (NequiPay POS y Nequi, y DaviPlata si la usas) elige «Sin restricciones».",
                "En «Límites de uso en segundo plano», agrega NequiPay POS y Nequi a «Apps que nunca se suspenden».",
                "Desactiva «Poner en suspensión las apps sin usar»."
            ),
            listOf(
                "com.samsung.android.lool" to "com.samsung.android.sm.battery.ui.BatteryActivity",
                "com.samsung.android.sm" to "com.samsung.android.sm.ui.battery.BatteryActivity"
            )
        ),
        HUAWEI(
            "Huawei / Honor",
            listOf("huawei", "honor"),
            listOf(
                "Abre «Inicio de aplicaciones» y pasa NequiPay POS y Nequi (y DaviPlata si la usas) a gestión manual.",
                "En ambas activa inicio automático, inicio secundario y ejecución en segundo plano.",
                "En la vista de apps recientes, fija NequiPay POS y Nequi con el candado."
            ),
            listOf(
                "com.huawei.systemmanager" to "com.huawei.systemmanager.startupmgr.ui.StartupNormalAppListActivity",
                "com.huawei.systemmanager" to "com.huawei.systemmanager.optimize.process.ProtectActivity",
                "com.hihonor.systemmanager" to "com.hihonor.systemmanager.startupmgr.ui.StartupNormalAppListActivity"
            )
        ),
        OPPO(
            "Oppo / Realme / OnePlus",
            listOf("oppo", "realme", "oneplus"),
            listOf(
                "Activa «Inicio automático» para NequiPay POS y también para Nequi (y DaviPlata si la usas).",
                "En Uso de batería de ambas apps permite la actividad en segundo plano.",
                "En la vista de apps recientes, bloquea NequiPay POS y Nequi para que no se cierren."
            ),
            listOf(
                "com.coloros.safecenter" to "com.coloros.safecenter.permission.startup.StartupAppListActivity",
                "com.coloros.safecenter" to "com.coloros.safecenter.startupapp.StartupAppListActivity",
                "com.oppo.safe" to "com.oppo.safe.permission.startup.StartupAppListActivity",
                "com.oneplus.security" to "com.oneplus.security.chainlaunch.view.ChainLaunchAppListActivity"
            )
        ),
        VIVO(
            "Vivo",
            listOf("vivo", "iqoo"),
            listOf(
                "Activa «Inicio automático» para NequiPay POS y también para Nequi (y DaviPlata si la usas).",
                "En Batería permite el consumo alto en segundo plano a ambas apps.",
                "En la vista de apps recientes, fija NequiPay POS y Nequi con el candado."
            ),
            listOf(
                "com.vivo.permissionmanager" to "com.vivo.permissionmanager.activity.BgStartUpManagerActivity",
                "com.iqoo.secure" to "com.iqoo.secure.ui.phoneoptimize.AddWhiteListActivity"
            )
        ),
        MOTOROLA(
            "Motorola",
            listOf("motorola", "moto"),
            listOf(
                "En Batería de cada app (NequiPay POS y Nequi, y DaviPlata si la usas) elige «Sin restricciones».",
                "Desactiva la «Batería adaptable».",
                "Desactiva «Pausar actividad si no se usa» en NequiPay POS y en Nequi."
            ),
            emptyList()
        )
    }

    private val GENERIC_STEPS = listOf(
        "En Batería de cada app (NequiPay POS y Nequi, y DaviPlata si la usas) elige «Sin restricciones».",
        "Permite a ambas la actividad y los datos en segundo plano; que no se pausen si no se usan.",
        "No cierres NequiPay POS ni Nequi desde la vista de apps recientes."
    )

    private fun oemFor(manufacturer: String): Oem? {
        val name = manufacturer.trim().lowercase()
        return Oem.values().firstOrNull { name in it.aliases }
    }

    fun getOemDisplayName(manufacturer: String = Build.MANUFACTURER): String {
        oemFor(manufacturer)?.let { return it.displayName }
        val normalized = manufacturer.trim()
        if (normalized.isEmpty() || normalized.lowercase() in setOf("unknown", "generic", "android")) {
            return "Android"
        }
        return normalized.replaceFirstChar { it.uppercase() }
    }

    fun getOemPowerSteps(manufacturer: String = Build.MANUFACTURER): List<String> =
        oemFor(manufacturer)?.steps ?: GENERIC_STEPS

    fun getPowerDiagnostics(context: Context): PowerDiagnostics {
        val appCtx = context.applicationContext
        val power = appCtx.getSystemService(PowerManager::class.java)
        val connectivity = appCtx.getSystemService(ConnectivityManager::class.java)
        val component = ComponentName(appCtx, NequiNotificationListenerService::class.java).flattenToString()
        val listeners = Settings.Secure.getString(appCtx.contentResolver, "enabled_notification_listeners").orEmpty()
        return PowerDiagnostics(
            batteryUnrestricted = power?.isIgnoringBatteryOptimizations(appCtx.packageName) == true,
            powerSaveMode = power?.isPowerSaveMode == true,
            isCharging = isPluggedIn(appCtx),
            backgroundRestricted = Build.VERSION.SDK_INT >= Build.VERSION_CODES.P &&
                appCtx.getSystemService(ActivityManager::class.java)?.isBackgroundRestricted == true,
            exactAlarmAllowed = canScheduleExactAlarmsCompat(appCtx),
            listenerEnabled = listeners.split(":").any { it.equals(component, ignoreCase = true) },
            listenerConnected = NequiNotificationListenerService.isConnected,
            manufacturer = Build.MANUFACTURER,
            keepAwakeWhileCharging = SecureConfigStore.getInstance(appCtx).isKeepAwakeWhileChargingEnabled(),
            dataSaverEnabled = connectivity?.restrictBackgroundStatus ==
                ConnectivityManager.RESTRICT_BACKGROUND_STATUS_ENABLED
        )
    }

    /**
     * Pantalla de autoinicio del fabricante, o los ajustes de la app si no existe. Algunos
     * equipos niegan el acceso aunque resuelva: el llamador debe capturar la excepción.
     */
    fun buildOemAutostartIntent(context: Context): Intent {
        for ((pkg, screen) in oemFor(Build.MANUFACTURER)?.autostartScreens.orEmpty()) {
            val intent = Intent()
                .setComponent(ComponentName(pkg, screen))
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
            val info = context.packageManager.resolveActivity(intent, 0)?.activityInfo
            if (info != null && info.exported) return intent
        }
        return Intent(
            Settings.ACTION_APPLICATION_DETAILS_SETTINGS,
            Uri.fromParts("package", context.packageName, null)
        ).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
    }
}
