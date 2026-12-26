package com.nequipos.agent.data.local

import androidx.room.ColumnInfo
import androidx.room.Entity
import androidx.room.PrimaryKey

@Entity(tableName = "pending_deposits")
data class PendingDepositEntity(
    @PrimaryKey(autoGenerate = true)
    val id: Long = 0,
    val accountAlias: String,
    val senderName: String,
    val amountCop: String,
    val rawNotification: String,
    val capturedAtIso: String,
    val capturedAtEpochMs: Long,
    val source: String = "ANDROID_NOTIFICATION",
    val retryCount: Int = 0,
    /** Motivo si el servidor rechazó el aviso. Se conserva para revisarlo, sin frenar la cola. */
    val rejectedReason: String? = null,
    @ColumnInfo(defaultValue = "'NEQUI'")
    val provider: String = "NEQUI"
)
