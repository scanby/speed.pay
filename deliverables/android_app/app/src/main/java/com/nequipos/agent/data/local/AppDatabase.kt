package com.nequipos.agent.data.local

import androidx.room.Dao
import androidx.room.Database
import androidx.room.Insert
import androidx.room.OnConflictStrategy
import androidx.room.Query
import androidx.room.Room
import androidx.room.RoomDatabase
import androidx.room.migration.Migration
import androidx.sqlite.db.SupportSQLiteDatabase
import android.content.Context

@Dao
interface PendingDepositDao {
    @Insert(onConflict = OnConflictStrategy.REPLACE)
    suspend fun insert(item: PendingDepositEntity): Long

    @Query("SELECT * FROM pending_deposits WHERE rejectedReason IS NULL ORDER BY capturedAtEpochMs ASC, id ASC")
    suspend fun getAllChronological(): List<PendingDepositEntity>

    @Query("SELECT * FROM pending_deposits WHERE id = :id")
    suspend fun findById(id: Long): PendingDepositEntity?

    @Query("DELETE FROM pending_deposits WHERE id = :id")
    suspend fun deleteById(id: Long)

    @Query("UPDATE pending_deposits SET retryCount = retryCount + 1 WHERE id = :id")
    suspend fun incrementRetry(id: Long)

    @Query("SELECT COUNT(*) FROM pending_deposits WHERE rejectedReason IS NULL")
    suspend fun countPending(): Int

    @Query("UPDATE pending_deposits SET rejectedReason = :reason WHERE id = :id")
    suspend fun markRejected(id: Long, reason: String)

    @Query("SELECT COUNT(*) FROM pending_deposits WHERE rejectedReason IS NOT NULL")
    suspend fun countRejected(): Int

    @Query("UPDATE pending_deposits SET rejectedReason = NULL WHERE rejectedReason IS NOT NULL")
    suspend fun requeueRejected()
}

@Database(entities = [PendingDepositEntity::class], version = 3, exportSchema = false)
abstract class AppDatabase : RoomDatabase() {
    abstract fun pendingDepositDao(): PendingDepositDao

    companion object {
        @Volatile
        private var INSTANCE: AppDatabase? = null

        private val MIGRATION_1_2 = object : Migration(1, 2) {
            override fun migrate(db: SupportSQLiteDatabase) {
                db.execSQL("ALTER TABLE pending_deposits ADD COLUMN rejectedReason TEXT")
            }
        }

        private val MIGRATION_2_3 = object : Migration(2, 3) {
            override fun migrate(db: SupportSQLiteDatabase) {
                db.execSQL("ALTER TABLE pending_deposits ADD COLUMN provider TEXT NOT NULL DEFAULT 'NEQUI'")
            }
        }

        fun getInstance(context: Context): AppDatabase {
            return INSTANCE ?: synchronized(this) {
                INSTANCE ?: Room.databaseBuilder(
                    context.applicationContext,
                    AppDatabase::class.java,
                    "nequipos_offline_queue.db"
                ).addMigrations(MIGRATION_1_2, MIGRATION_2_3).build().also { INSTANCE = it }
            }
        }
    }
}
