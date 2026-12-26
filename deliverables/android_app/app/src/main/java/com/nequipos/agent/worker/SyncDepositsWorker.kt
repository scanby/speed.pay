package com.nequipos.agent.worker

import android.app.NotificationChannel
import android.app.NotificationManager
import android.content.Context
import android.os.Build
import androidx.core.app.NotificationCompat
import androidx.work.BackoffPolicy
import androidx.work.Constraints
import androidx.work.CoroutineWorker
import androidx.work.ExistingPeriodicWorkPolicy
import androidx.work.ExistingWorkPolicy
import androidx.work.ForegroundInfo
import androidx.work.NetworkType
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.OutOfQuotaPolicy
import androidx.work.PeriodicWorkRequestBuilder
import androidx.work.WorkManager
import androidx.work.WorkRequest
import androidx.work.WorkerParameters
import com.nequipos.agent.R
import com.nequipos.agent.data.local.AppDatabase
import com.nequipos.agent.data.remote.DepositSyncManager
import java.util.concurrent.TimeUnit

class SyncDepositsWorker(
    appContext: Context,
    params: WorkerParameters
) : CoroutineWorker(appContext, params) {

    override suspend fun doWork(): Result {
        val result = DepositSyncManager.syncPendingQueue(applicationContext)
        return if (result.needsRetry) Result.retry() else Result.success()
    }

    // Android < 12 ejecuta el trabajo urgente como servicio en primer plano y exige este aviso
    override suspend fun getForegroundInfo(): ForegroundInfo {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            applicationContext.getSystemService(NotificationManager::class.java).createNotificationChannel(
                NotificationChannel(CHANNEL_ID, "Envío de pagos", NotificationManager.IMPORTANCE_LOW)
            )
        }
        val notification = NotificationCompat.Builder(applicationContext, CHANNEL_ID)
            .setContentTitle("Enviando pagos al servidor")
            .setSmallIcon(R.drawable.ic_notification)
            .setPriority(NotificationCompat.PRIORITY_LOW)
            .build()
        return ForegroundInfo(NOTIFICATION_ID, notification)
    }

    companion object {
        private const val UNIQUE_SYNC_WORK = "nequipos_chronological_sync"
        private const val UNIQUE_SAFETY_NET_WORK = "nequipos_safety_net_sync"
        private const val CHANNEL_ID = "nequipos_sync_channel"
        private const val NOTIFICATION_ID = 4092

        private fun networkConstraints() = Constraints.Builder()
            .setRequiredNetworkType(NetworkType.CONNECTED)
            .build()

        /** Envía la cola ya mismo, sin esperar el reintento de WorkManager. */
        suspend fun flushNow(context: Context) {
            val dao = AppDatabase.getInstance(context.applicationContext).pendingDepositDao()
            if (dao.countPending() == 0) return
            if (DepositSyncManager.syncPendingQueue(context).needsRetry) {
                enqueue(context)
            }
        }

        fun enqueuePeriodicSafetyNet(context: Context) {
            val request = PeriodicWorkRequestBuilder<SyncDepositsWorker>(15, TimeUnit.MINUTES)
                .setConstraints(networkConstraints())
                .build()
            WorkManager.getInstance(context).enqueueUniquePeriodicWork(
                UNIQUE_SAFETY_NET_WORK,
                ExistingPeriodicWorkPolicy.KEEP,
                request
            )
        }

        fun enqueue(context: Context) {
            val request = OneTimeWorkRequestBuilder<SyncDepositsWorker>()
                .setConstraints(networkConstraints())
                .setExpedited(OutOfQuotaPolicy.RUN_AS_NON_EXPEDITED_WORK_REQUEST)
                .setBackoffCriteria(BackoffPolicy.EXPONENTIAL, WorkRequest.MIN_BACKOFF_MILLIS, TimeUnit.MILLISECONDS)
                .build()

            // REPLACE garantiza ejecución inmediata al capturar un nuevo pago o pulsar sincronizar
            WorkManager.getInstance(context).enqueueUniqueWork(
                UNIQUE_SYNC_WORK,
                ExistingWorkPolicy.REPLACE,
                request
            )
        }
    }
}
