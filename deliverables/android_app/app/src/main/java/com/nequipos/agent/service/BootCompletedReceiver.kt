package com.nequipos.agent.service

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.os.UserManager
import com.nequipos.agent.worker.SyncDepositsWorker

class BootCompletedReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent?) {
        if (intent?.action !in RESTART_ACTIONS) return
        // Antes del primer desbloqueo la configuración cifrada y la cola no son accesibles;
        // BOOT_COMPLETED llega después y hace el arranque.
        if (context.getSystemService(UserManager::class.java)?.isUserUnlocked == false) return

        AgentForegroundService.ensureRunning(context)
        PowerWatchdogReceiver.schedule(context)
        try {
            SyncDepositsWorker.enqueue(context)
            SyncDepositsWorker.enqueuePeriodicSafetyNet(context)
        } catch (_: Exception) {
        }
    }

    private companion object {
        val RESTART_ACTIONS = setOf(
            Intent.ACTION_BOOT_COMPLETED,
            Intent.ACTION_LOCKED_BOOT_COMPLETED,
            "android.intent.action.QUICKBOOT_POWERON",
            Intent.ACTION_MY_PACKAGE_REPLACED
        )
    }
}
