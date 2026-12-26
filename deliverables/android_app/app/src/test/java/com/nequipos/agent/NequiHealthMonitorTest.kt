package com.nequipos.agent

import com.nequipos.agent.data.remote.VerifyConnectionResult
import com.nequipos.agent.power.HealthSeverity
import com.nequipos.agent.power.NequiHealthMonitor
import com.nequipos.agent.power.NequiHealthStatus
import com.nequipos.agent.power.OemPowerHelper
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class NequiHealthMonitorTest {

    private fun status(
        installed: Boolean = true,
        enabled: Boolean = true,
        forceStopped: Boolean = false,
        batteryUnrestricted: Boolean? = true,
        powerSaveMode: Boolean = false,
        dataSaverEnabled: Boolean = false,
        pushSuspectedAsleep: Boolean = false,
        activeNotifCount: Int? = 0
    ): NequiHealthStatus {
        val (severity, warnings) = NequiHealthMonitor.computeSeverityAndWarnings(
            installed, enabled, forceStopped, batteryUnrestricted, powerSaveMode,
            dataSaverEnabled, pushSuspectedAsleep, activeNotifCount
        )
        return NequiHealthStatus(
            installed, if (installed) "com.nequi.MobileApp" else null, enabled, forceStopped,
            batteryUnrestricted, powerSaveMode, dataSaverEnabled, false, pushSuspectedAsleep,
            0L, activeNotifCount, warnings, severity
        )
    }

    private fun alertKeys(status: NequiHealthStatus) = NequiHealthMonitor.activeAlerts(status).map { it.key }

    private fun title(status: NequiHealthStatus, enabled: Boolean = true, connected: Boolean = true) =
        NequiHealthMonitor.foregroundStatusText(enabled, connected, status, true, 0).title

    @Test
    fun `healthy phone is optimal without warnings or alerts`() {
        val healthy = status()
        assertEquals(HealthSeverity.OPTIMAL, healthy.severity)
        assertTrue(healthy.warnings.isEmpty())
        assertTrue(alertKeys(healthy).isEmpty())
    }

    @Test
    fun `stopped or disabled Nequi is critical`() {
        assertEquals(HealthSeverity.CRITICAL, status(forceStopped = true).severity)
        assertEquals(listOf("nequi_stopped"), alertKeys(status(forceStopped = true)))
        assertEquals(HealthSeverity.CRITICAL, status(enabled = false).severity)
        assertEquals(listOf("nequi_disabled"), alertKeys(status(enabled = false)))
    }

    @Test
    fun `unknown battery state is never reported as restricted`() {
        val unknown = status(batteryUnrestricted = null)
        assertEquals(HealthSeverity.UNKNOWN, unknown.severity)
        assertTrue(unknown.warnings.isEmpty())
        assertTrue(alertKeys(unknown).isEmpty())
        assertEquals(HealthSeverity.WARNING, status(batteryUnrestricted = false).severity)
        assertEquals(listOf("nequi_battery"), alertKeys(status(batteryUnrestricted = false)))
    }

    @Test
    fun `battery and data savers warn`() {
        assertEquals(HealthSeverity.WARNING, status(powerSaveMode = true).severity)
        assertEquals(HealthSeverity.WARNING, status(dataSaverEnabled = true).severity)
        assertEquals(listOf("power_save", "data_saver"), alertKeys(status(powerSaveMode = true, dataSaverEnabled = true)))
    }

    @Test
    fun `notification saturation warns from twenty`() {
        assertEquals(HealthSeverity.OPTIMAL, status(activeNotifCount = 19).severity)
        assertEquals(HealthSeverity.WARNING, status(activeNotifCount = 20).severity)
        assertEquals(HealthSeverity.OPTIMAL, status(activeNotifCount = null).severity)
    }

    @Test
    fun `suspected asleep push is critical`() {
        assertEquals(HealthSeverity.CRITICAL, status(pushSuspectedAsleep = true).severity)
        assertEquals(listOf("push_asleep"), alertKeys(status(pushSuspectedAsleep = true)))
    }

    @Test
    fun `missing app is unknown rather than broken`() {
        assertEquals(HealthSeverity.UNKNOWN, status(installed = false, enabled = false).severity)
        assertTrue(alertKeys(status(installed = false, enabled = false)).isEmpty())
    }

    @Test
    fun `push counts only from shortly before the SMS`() {
        val smsAt = 1_000_000L
        assertTrue(NequiHealthMonitor.isPushMissing(0L, smsAt))
        assertTrue(NequiHealthMonitor.isPushMissing(smsAt - 60_001L, smsAt))
        assertFalse(NequiHealthMonitor.isPushMissing(smsAt - 60_000L, smsAt))
        assertFalse(NequiHealthMonitor.isPushMissing(smsAt + 30_000L, smsAt))
    }

    @Test
    fun `alerts repeat at most every thirty minutes`() {
        val now = 10_000_000L
        assertTrue(NequiHealthMonitor.shouldAlert(0L, now))
        assertFalse(NequiHealthMonitor.shouldAlert(now - 29 * 60_000L, now))
        assertTrue(NequiHealthMonitor.shouldAlert(now - 30 * 60_000L, now))
        assertTrue(NequiHealthMonitor.shouldAlert(now + 60_000L, now))
    }

    @Test
    fun `persistent notification only says listening when it is`() {
        assertTrue(title(status()).contains("escuchando"))
        assertFalse(title(status(), enabled = false).contains("escuchando"))
        assertFalse(title(status(), connected = false).contains("escuchando"))
        assertFalse(title(status(forceStopped = true)).contains("escuchando"))
        assertFalse(title(status(enabled = false)).contains("escuchando"))
        assertFalse(title(status(pushSuspectedAsleep = true)).contains("escuchando"))
        val queued = NequiHealthMonitor.foregroundStatusText(true, true, status(), true, 3)
        assertTrue(queued.text.contains("3 pago(s)"))
    }

    @Test
    fun `every manufacturer asks to protect both apps`() {
        for (manufacturer in listOf("xiaomi", "samsung", "huawei", "oppo", "vivo", "motorola", "google")) {
            val steps = OemPowerHelper.getOemPowerSteps(manufacturer).joinToString(" ")
            assertTrue(manufacturer, steps.contains("NequiPay POS"))
            assertTrue(manufacturer, Regex("\\bNequi\\b").containsMatchIn(steps))
        }
    }

    @Test
    fun `token verification tells wrong token from other answers`() {
        val ok = VerifyConnectionResult.fromHttp(200, """{"github_repo":"a/b"}""")
        assertTrue(ok.tokenValid)
        assertEquals("a/b", ok.serverGithubRepo)
        for (result in listOf(
            VerifyConnectionResult.fromHttp(401, ""),
            VerifyConnectionResult.fromHttp(404, ""),
            VerifyConnectionResult.fromHttp(200, "<html></html>")
        )) {
            assertTrue(result.serverReachable)
            assertFalse(result.tokenValid)
        }
    }
}
