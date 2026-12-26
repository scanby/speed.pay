package com.nequipos.agent.ui

import android.Manifest
import android.content.ComponentName
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.PowerManager
import android.provider.Settings
import android.text.InputType
import android.widget.Button
import android.widget.CheckBox
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import android.widget.Toast
import androidx.activity.result.contract.ActivityResultContracts
import com.google.android.material.dialog.MaterialAlertDialogBuilder
import com.google.android.material.materialswitch.MaterialSwitch
import com.google.android.material.snackbar.Snackbar
import com.nequipos.agent.audio.PhoneVoiceAnnouncer
import com.nequipos.agent.databinding.ActivityConfigBinding
import com.nequipos.agent.power.NequiHealthMonitor
import com.nequipos.agent.power.OemPowerHelper
import android.os.Handler
import android.os.Looper
import android.view.View
import android.content.ClipData
import android.content.ClipboardManager
import com.nequipos.agent.R
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import androidx.core.content.FileProvider
import com.journeyapps.barcodescanner.ScanContract
import com.journeyapps.barcodescanner.ScanOptions
import com.nequipos.agent.BuildConfig
import com.nequipos.agent.data.local.AppDatabase
import com.nequipos.agent.data.local.PendingDepositEntity
import com.nequipos.agent.data.local.SecureConfigStore
import com.nequipos.agent.data.remote.AndroidReleaseCheck
import com.nequipos.agent.data.remote.AppUpdaterClient
import com.nequipos.agent.data.remote.DepositSyncManager
import com.nequipos.agent.data.remote.PosApiClient
import com.nequipos.agent.data.remote.SyncQueueResult
import com.nequipos.agent.domain.model.ServerConfig
import com.nequipos.agent.domain.parser.NequiNotificationParser
import com.nequipos.agent.service.AgentForegroundService
import com.nequipos.agent.service.NequiNotificationListenerService
import com.nequipos.agent.worker.SyncDepositsWorker
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.json.JSONObject
import java.io.File
import java.time.Instant
import java.time.ZoneOffset
import java.time.format.DateTimeFormatter

class ConfigActivity : AppCompatActivity() {

    private val activityScope = CoroutineScope(SupervisorJob() + Dispatchers.IO)

    private lateinit var store: SecureConfigStore
    private lateinit var ipInput: EditText
    private lateinit var portInput: EditText
    private lateinit var tokenInput: EditText
    private lateinit var aliasInput: EditText
    private lateinit var repoInput: EditText
    private lateinit var queueStatusText: TextView
    private lateinit var systemStatusText: TextView
    private lateinit var connectionResultText: TextView
    private lateinit var updateStatusText: TextView
    private lateinit var eventsLogText: TextView
    private lateinit var autoClearNequiCheck: MaterialSwitch
    private lateinit var smsCaptureCheck: MaterialSwitch

    private lateinit var binding: ActivityConfigBinding
    private val handler = Handler(Looper.getMainLooper())
    private var pendingCount = 0
    private var verifiedServer: Boolean? = null
    private val refreshTask = object : Runnable {
        override fun run() { if (pinUnlocked) { refreshSystemStatus(); refreshPendingCount() }; handler.postDelayed(this, 5000) }
    }
    private var pinUnlocked = false
    private var suppressAutoClearEvent = false
    private var suppressSmsToggleEvent = false
    private var pendingReleaseDownload: AndroidReleaseCheck? = null

    private val smsPermLauncher = registerForActivityResult(
        ActivityResultContracts.RequestPermission()
    ) { granted ->
        if (granted) {
            store.setSmsCaptureEnabled(true)
            Toast.makeText(this, "Respaldo por SMS activado", Toast.LENGTH_SHORT).show()
        } else {
            store.setSmsCaptureEnabled(false)
            suppressSmsToggleEvent = true
            smsCaptureCheck.isChecked = false
            suppressSmsToggleEvent = false
            Toast.makeText(
                this,
                "Permiso de SMS denegado. La captura por notificaciones sigue activa.",
                Toast.LENGTH_LONG
            ).show()
        }
        refreshSystemStatus()
        activityScope.launch {
            AgentForegroundService.dispatchHeartbeatOnce(applicationContext)
        }
    }

    private val notifPermLauncher = registerForActivityResult(
        ActivityResultContracts.RequestPermission()
    ) { granted ->
        if (!granted) {
            Toast.makeText(
                this,
                "Se recomienda permitir notificaciones para mantener el servicio activo.",
                Toast.LENGTH_LONG
            ).show()
        }
    }

    private val unknownSourcesLauncher = registerForActivityResult(
        ActivityResultContracts.StartActivityForResult()
    ) {
        val pending = pendingReleaseDownload
        if (pending != null && packageManager.canRequestPackageInstalls()) {
            pendingReleaseDownload = null
            startApkDownloadAndInstall(pending)
        }
    }

    private val qrLauncher = registerForActivityResult(ScanContract()) { result ->
        val raw = result.contents ?: return@registerForActivityResult
        try {
            val json = JSONObject(raw)
            ipInput.setText(json.getString("server_ip"))
            portInput.setText(json.optInt("server_port", 8000).toString())
            tokenInput.setText(json.getString("api_token"))
            if (saveCurrentConfig()) {
                Toast.makeText(this, "Configuración cargada desde QR", Toast.LENGTH_SHORT).show()
                testServerConnection()
            }
        } catch (e: Exception) {
            Toast.makeText(this, "QR inválido: ${e.message}", Toast.LENGTH_LONG).show()
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        store = SecureConfigStore(this)
        requestNotificationPermissionIfNeeded()
        AgentForegroundService.ensureRunning(this)

        setupUi()
        promptPinGate()
    }

    override fun onResume() {
        super.onResume()
        handler.removeCallbacks(refreshTask)
        handler.post(refreshTask)
        if (pinUnlocked) {
            if (isNotificationListenerEnabled()) {
                NequiNotificationListenerService.requestRebindIfNeeded(this)
            }
            refreshSystemStatus()
            refreshPendingCount()
        }
    }

    override fun onPause() {
        handler.removeCallbacks(refreshTask)
        super.onPause()
    }

    override fun onDestroy() {
        activityScope.cancel()
        super.onDestroy()
    }

    private fun requestNotificationPermissionIfNeeded() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            val granted = ContextCompat.checkSelfPermission(
                this,
                Manifest.permission.POST_NOTIFICATIONS
            ) == PackageManager.PERMISSION_GRANTED
            if (!granted) {
                notifPermLauncher.launch(Manifest.permission.POST_NOTIFICATIONS)
            }
        }
    }

    private fun promptPinGate() {
        if (!store.hasPinConfigured()) {
            askCreateInitialPin()
            return
        }

        val pinField = EditText(this).apply {
            inputType = InputType.TYPE_CLASS_NUMBER or InputType.TYPE_NUMBER_VARIATION_PASSWORD
            hint = "PIN de seguridad (4-8 dígitos)"
        }
        MaterialAlertDialogBuilder(this)
            .setTitle("Acceso Protegido")
            .setMessage("Ingresa el PIN local para modificar la configuración del servidor POS.")
            .setView(pinField)
            .setCancelable(false)
            .setPositiveButton("Desbloquear") { _, _ ->
                if (!store.verifyPin(pinField.text.toString())) {
                    Toast.makeText(this, "PIN incorrecto", Toast.LENGTH_SHORT).show()
                    promptPinGate()
                } else {
                    pinUnlocked = true
                    loadSavedValues()
                }
            }
            .show()
    }

    private fun askCreateInitialPin() {
        val pinField = EditText(this).apply {
            inputType = InputType.TYPE_CLASS_NUMBER or InputType.TYPE_NUMBER_VARIATION_PASSWORD
            hint = "Nuevo PIN (mínimo 4 dígitos)"
        }
        MaterialAlertDialogBuilder(this)
            .setTitle("Crear PIN Local")
            .setMessage("Protege la configuración del punto de venta en este teléfono.")
            .setView(pinField)
            .setCancelable(false)
            .setPositiveButton("Guardar PIN") { _, _ ->
                val pin = pinField.text.toString().trim()
                if (pin.length < 4) {
                    Toast.makeText(this, "PIN muy corto (mínimo 4 dígitos)", Toast.LENGTH_SHORT).show()
                    askCreateInitialPin()
                } else {
                    store.setPin(pin)
                    pinUnlocked = true
                    loadSavedValues()
                }
            }
            .show()
    }

    private fun setupUi() {
        binding = ActivityConfigBinding.inflate(layoutInflater)
        setContentView(binding.root)
        binding.toolbar.subtitle = "Versión ${BuildConfig.VERSION_NAME}"
        ipInput = binding.ipInput; portInput = binding.portInput; tokenInput = binding.tokenInput
        aliasInput = binding.aliasInput; repoInput = binding.repoInput
        queueStatusText = binding.queueStatus; systemStatusText = binding.systemStatus
        connectionResultText = binding.connectionResult; updateStatusText = binding.updateStatus
        eventsLogText = binding.eventsLog; autoClearNequiCheck = binding.autoClear; smsCaptureCheck = binding.smsCapture
        binding.scanQr.setOnClickListener { qrLauncher.launch(ScanOptions().apply { setDesiredBarcodeFormats(ScanOptions.QR_CODE); setPrompt("Escanea el QR del servidor"); setBeepEnabled(true) }) }
        binding.saveOnly.setOnClickListener { saveCurrentConfig() }
        binding.saveTest.setOnClickListener { if (saveCurrentConfig()) testServerConnection() }
        binding.advancedToggle.setOnClickListener { toggle(binding.advancedSection) }
        binding.logsToggle.setOnClickListener { toggle(binding.logsSection) }
        binding.copyLogs.setOnClickListener { (getSystemService(CLIPBOARD_SERVICE) as ClipboardManager).setPrimaryClip(ClipData.newPlainText("Diagnóstico", eventsLogText.text)); Toast.makeText(this, "Eventos copiados", Toast.LENGTH_SHORT).show() }
        binding.refreshLogs.setOnClickListener { refreshSystemStatus(); refreshPendingCount() }
        binding.notificationFix.setOnClickListener { openSettings(Intent(Settings.ACTION_NOTIFICATION_LISTENER_SETTINGS)) }
        binding.restrictedFix.setOnClickListener { showAppSettingsGuide() }
        binding.agentBatteryFix.setOnClickListener { requestBatteryExemption() }
        binding.nequiBatteryFix.setOnClickListener { openSettings(NequiHealthMonitor.buildNequiAppSettingsIntent(this)) }
        binding.daviplataSettings.setOnClickListener { openSettings(NequiHealthMonitor.buildDaviplataAppSettingsIntent(this)) }
        binding.alarmFix.setOnClickListener { if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) openSettings(Intent(Settings.ACTION_REQUEST_SCHEDULE_EXACT_ALARM, Uri.parse("package:$packageName"))) }
        binding.openNequi.setOnClickListener { NequiHealthMonitor.buildOpenNequiIntent(this)?.let { openSettings(it) } ?: Toast.makeText(this, "No se puede abrir Nequi", Toast.LENGTH_LONG).show() }
        binding.keepAwake.isChecked = store.isKeepAwakeWhileChargingEnabled()
        binding.keepAwake.setOnCheckedChangeListener { _, checked -> store.setKeepAwakeWhileChargingEnabled(checked); AgentForegroundService.refreshPowerLocks(applicationContext) }
        binding.oemSettings.text = "Ajustes de ${OemPowerHelper.getOemDisplayName()}"
        binding.oemSettings.setOnClickListener { MaterialAlertDialogBuilder(this).setTitle(binding.oemSettings.text).setMessage(OemPowerHelper.getOemPowerSteps().joinToString("\n\n")).setPositiveButton("Abrir ajustes") { _, _ -> openSettings(OemPowerHelper.buildOemAutostartIntent(this)) }.setNegativeButton("Cerrar", null).show() }
        autoClearNequiCheck.setOnCheckedChangeListener { _, checked -> if (!suppressAutoClearEvent) { store.setAutoClearNequiEnabled(checked); refreshSystemStatus() } }
        smsCaptureCheck.setOnCheckedChangeListener { _, checked ->
            if (!suppressSmsToggleEvent) {
                if (checked && !hasSmsPermission()) smsPermLauncher.launch(Manifest.permission.RECEIVE_SMS)
                else { store.setSmsCaptureEnabled(checked); refreshSystemStatus(); activityScope.launch { AgentForegroundService.dispatchHeartbeatOnce(applicationContext) } }
            }
        }
        binding.clearNow.setOnClickListener { val n = NequiNotificationListenerService.clearAllNequiNotificationsNow(applicationContext); Toast.makeText(this, if (n < 0) "El lector no está conectado" else "Notificaciones limpiadas: $n", Toast.LENGTH_SHORT).show(); refreshSystemStatus() }
        binding.phoneVoice.isChecked = store.isPhoneVoiceEnabled()
        binding.phoneVoice.setOnCheckedChangeListener { _, checked -> store.setPhoneVoiceEnabled(checked) }
        binding.testPhoneVoice.setOnClickListener {
            PhoneVoiceAnnouncer.speakTest(applicationContext) { _, message ->
                if (!isDestroyed) Snackbar.make(binding.root, message, Snackbar.LENGTH_LONG).setTextMaxLines(4).show()
            }
        }
        binding.sendTest.setOnClickListener { enqueueTestPayment() }
        binding.syncNow.setOnClickListener { syncQueue(false) }
        binding.retryRejected.setOnClickListener { syncQueue(true) }
        binding.checkUpdate.setOnClickListener { checkForAppUpdates() }
        updateStatusText.text = "Versión instalada: v${BuildConfig.VERSION_NAME} · Sin verificar"
    }

    private fun toggle(view: View) { view.visibility = if (view.visibility == View.VISIBLE) View.GONE else View.VISIBLE }
    private fun openSettings(intent: Intent) { try { startActivity(intent) } catch (_: Exception) { Toast.makeText(this, "No se pueden abrir estos ajustes", Toast.LENGTH_LONG).show() } }
    private fun syncQueue(retryRejected: Boolean) {
        activityScope.launch {
            val dao = AppDatabase.getInstance(applicationContext).pendingDepositDao()
            val before = dao.countPending()
            val result = if (retryRejected) DepositSyncManager.retryRejectedAndSync(applicationContext) else DepositSyncManager.syncPendingQueue(applicationContext)
            if (result.needsRetry) SyncDepositsWorker.enqueue(applicationContext)
            withContext(Dispatchers.Main) {
                val message = when (result) {
                    is SyncQueueResult.AllSynced -> if (before == 0 && !retryRejected) "No hay avisos pendientes" else "Avisos enviados"
                    is SyncQueueResult.SyncedWithRejections -> "Enviados: ${result.syncedCount} · Rechazados: ${result.rejectedCount}. Revisa esos pagos en Nequi / DaviPlata."
                    is SyncQueueResult.NotConfigured -> "Configura el servidor primero"
                    is SyncQueueResult.Failed -> "No se pudieron enviar: ${result.detail}"
                }
                Toast.makeText(this@ConfigActivity, message, Toast.LENGTH_LONG).show(); refreshPendingCount()
            }
        }
    }

    private fun loadSavedValues() {
        val cfg = store.getServerConfig()
        ipInput.setText(cfg.serverIp)
        portInput.setText(cfg.serverPort.toString())
        tokenInput.setText(cfg.apiToken)
        aliasInput.setText(cfg.accountAlias)
        repoInput.setText(cfg.githubRepo)
        suppressAutoClearEvent = true
        autoClearNequiCheck.isChecked = store.isAutoClearNequiEnabled()
        suppressAutoClearEvent = false
        suppressSmsToggleEvent = true
        smsCaptureCheck.isChecked = store.isSmsCaptureEnabled() && hasSmsPermission()
        suppressSmsToggleEvent = false
        if (isNotificationListenerEnabled()) {
            NequiNotificationListenerService.requestRebindIfNeeded(this)
        }
        refreshSystemStatus()
        refreshPendingCount()
    }

    private fun saveCurrentConfig(): Boolean {
        val ip = ipInput.text.toString().trim()
        val port = portInput.text.toString().toIntOrNull()
        binding.ipInputLayout.error = if (ip.isEmpty()) "Ingresa la IP del servidor" else null
        binding.portInputLayout.error = if (port == null || port !in 1024..65535) "Puerto válido: 1024–65535" else null
        if (ip.isEmpty() || port == null || port !in 1024..65535) return false
        verifiedServer = null
        val alias = aliasInput.text.toString().trim().ifEmpty { "Caja Principal" }
        val repo = repoInput.text.toString().trim().ifEmpty { ServerConfig.DEFAULT_GITHUB_REPO }
        aliasInput.setText(alias)
        repoInput.setText(SecureConfigStore.normalizeRepo(repo).ifEmpty { ServerConfig.DEFAULT_GITHUB_REPO })

        val cfg = ServerConfig(
            serverIp = ip,
            serverPort = port,
            apiToken = tokenInput.text.toString(),
            accountAlias = alias,
            githubRepo = repoInput.text.toString()
        )
        store.saveServerConfig(cfg)
        store.setAutoClearNequiEnabled(autoClearNequiCheck.isChecked)
        activityScope.launch {
            AgentForegroundService.dispatchHeartbeatOnce(applicationContext)
        }
        Toast.makeText(this, "Configuración guardada", Toast.LENGTH_SHORT).show()
        refreshSystemStatus()
        return true
    }

    private fun testServerConnection() {
        val cfg = store.getServerConfig()
        connectionResultText.text = "Probando conexión con ${cfg.serverIp}:${cfg.serverPort}..."
        activityScope.launch {
            val result = PosApiClient().verifyConnection(cfg)
            if (result.tokenValid && result.serverGithubRepo.isNotBlank()) store.updateGithubRepoIfValid(result.serverGithubRepo)
            if (result.tokenValid) AgentForegroundService.dispatchHeartbeatOnce(applicationContext)
            withContext(Dispatchers.Main) {
                verifiedServer = result.tokenValid
                connectionResultText.text = when { result.tokenValid -> "Vinculado · ${result.message}"; result.serverReachable -> "Servidor alcanzable · ${result.message}"; else -> result.message }
                if (result.tokenValid && result.serverGithubRepo.isNotBlank()) repoInput.setText(SecureConfigStore.normalizeRepo(result.serverGithubRepo))
                refreshSystemStatus()
                Toast.makeText(this@ConfigActivity, result.message, Toast.LENGTH_LONG).show()
            }
        }
    }

    private fun checkForAppUpdates() {
        val cfg = store.getServerConfig()
        updateStatusText.text = "Consultando GitHub Releases (${cfg.githubRepo})..."
        activityScope.launch {
            val result = AppUpdaterClient().checkLatestRelease(cfg.githubRepo)
            withContext(Dispatchers.Main) {
                updateStatusText.text = result.message
                if (result.updateAvailable && !result.apkDownloadUrl.isNullOrBlank()) {
                    showUpdateAvailableDialog(result)
                } else {
                    Toast.makeText(this@ConfigActivity, result.message, Toast.LENGTH_LONG).show()
                }
            }
        }
    }

    private fun showUpdateAvailableDialog(release: AndroidReleaseCheck) {
        val notesPreview = release.releaseNotes.trim().take(500).ifBlank {
            "Nueva compilación disponible para el agente Android."
        }
        MaterialAlertDialogBuilder(this)
            .setTitle("Actualización Disponible: v${release.latestVersion}")
            .setMessage("Versión actual: v${release.currentVersion}\n\n$notesPreview")
            .setPositiveButton("Descargar e Instalar") { _, _ ->
                if (!packageManager.canRequestPackageInstalls()) {
                    pendingReleaseDownload = release
                    MaterialAlertDialogBuilder(this)
                        .setTitle("Permiso para instalar APK")
                        .setMessage("Activa 'Permitir desde esta fuente' para NequiPay POS y luego regresa automáticamente a instalar la actualización.")
                        .setPositiveButton("Abrir Ajuste") { _, _ ->
                            val intent = Intent(
                                Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES,
                                Uri.parse("package:$packageName")
                            )
                            unknownSourcesLauncher.launch(intent)
                        }
                        .setNegativeButton("Cancelar", null)
                        .show()
                } else {
                    startApkDownloadAndInstall(release)
                }
            }
            .setNegativeButton("Más tarde", null)
            .show()
    }

    private fun startApkDownloadAndInstall(release: AndroidReleaseCheck) {
        val apkUrl = release.apkDownloadUrl ?: return
        updateStatusText.text = "Descargando v${release.latestVersion}... 0%"
        activityScope.launch {
            try {
                val apkFile = AppUpdaterClient().downloadApkAndVerify(
                    apkUrl = apkUrl,
                    sha256SumsUrl = release.sha256SumsUrl,
                    cacheDir = cacheDir
                ) { pct ->
                    runOnUiThread {
                        updateStatusText.text = "Descargando v${release.latestVersion}... $pct%"
                    }
                }
                withContext(Dispatchers.Main) {
                    updateStatusText.text = "Descarga verificada (SHA-256). Abriendo instalador..."
                    launchApkInstaller(apkFile)
                }
            } catch (e: Exception) {
                withContext(Dispatchers.Main) {
                    updateStatusText.text = "Error al actualizar: ${e.message}"
                    Toast.makeText(this@ConfigActivity, "Error: ${e.message}", Toast.LENGTH_LONG).show()
                }
            }
        }
    }

    private fun launchApkInstaller(apkFile: File) {
        val uri = FileProvider.getUriForFile(
            this,
            "${BuildConfig.APPLICATION_ID}.fileprovider",
            apkFile
        )
        val installIntent = Intent(Intent.ACTION_VIEW).apply {
            setDataAndType(uri, "application/vnd.android.package-archive")
            addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
            addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        }
        startActivity(installIntent)
    }

    private fun enqueueTestPayment() {
        if (!saveCurrentConfig()) return
        val cfg = store.getServerConfig()
        if (!cfg.isConfigured) {
            Toast.makeText(this, "Completa IP, Puerto, Token y Alias primero", Toast.LENGTH_LONG).show()
            return
        }
        if (store.isPhoneVoiceEnabled()) {
            PhoneVoiceAnnouncer.announcePayment(applicationContext, "15000.00", isTest = true)
        }
        val nowMs = System.currentTimeMillis()
        val isoNow = DateTimeFormatter.ISO_INSTANT.format(
            Instant.ofEpochMilli(nowMs).atOffset(ZoneOffset.UTC)
        )

        activityScope.launch {
            val dao = AppDatabase.getInstance(applicationContext).pendingDepositDao()
            val testId = dao.insert(
                PendingDepositEntity(
                    accountAlias = cfg.accountAlias,
                    senderName = "Prueba Dispositivo Android",
                    amountCop = "15000.00",
                    rawNotification = "Prueba del dispositivo Android por \$15.000 (no es un pago)",
                    capturedAtIso = isoNow,
                    capturedAtEpochMs = nowMs,
                    source = "MANUAL_TEST"
                )
            )
            store.appendDiagnosticEvent("Pago de prueba $15.000 encolado manualmente")
            val res = DepositSyncManager.syncPendingQueue(applicationContext)
            if (res.needsRetry) {
                SyncDepositsWorker.enqueue(applicationContext)
            }
            // Resultado de esta prueba, no del resto de la cola
            val queuedTest = dao.findById(testId)
            withContext(Dispatchers.Main) {
                val msg = when {
                    queuedTest == null -> "Prueba recibida por el servidor (no cuenta como pago)"
                    queuedTest.rejectedReason != null -> queuedTest.rejectedReason
                    res is SyncQueueResult.Failed -> "Prueba en cola: ${res.detail}"
                    else -> "Prueba en cola: falta configurar el servidor"
                }
                Toast.makeText(this@ConfigActivity, msg, Toast.LENGTH_SHORT).show()
                refreshPendingCount()
            }
        }
    }

    private fun refreshPendingCount() {
        activityScope.launch {
            val dao = AppDatabase.getInstance(applicationContext).pendingDepositDao()
            val count = dao.countPending()
            val rejected = dao.countRejected()
            val syncInfo = store.getLastSyncStatus()
            val events = store.getDiagnosticEvents()
            withContext(Dispatchers.Main) {
                pendingCount = count
                queueStatusText.text = "Avisos pendientes: $count\nÚltima sincronización: $syncInfo"
                binding.rejectedCard.visibility = if (rejected > 0) View.VISIBLE else View.GONE
                binding.rejectedTitle.text = "El servidor rechazó $rejected avisos"
                binding.rejectedSummary.text = syncInfo
                refreshSystemStatus()
                eventsLogText.text = events
            }
        }
    }

    private fun refreshSystemStatus() {
        val power = OemPowerHelper.getPowerDiagnostics(this)
        val nequi = NequiHealthMonitor.inspect(this)
        val configured = store.getServerConfig().isConfigured
        val listening = power.listenerEnabled && power.listenerConnected
        val title = when { !listening -> "No está escuchando"; !configured -> "Falta vincular"; pendingCount > 0 -> "Guardando avisos sin enviar"; verifiedServer != true || nequi.warnings.isNotEmpty() || !power.batteryUnrestricted -> "Atención requerida"; else -> "Escuchando pagos" }
        binding.heroTitle.text = title
        val color = when (title) { "Escuchando pagos" -> R.color.status_ok; "No está escuchando", "Falta vincular" -> R.color.status_error; else -> R.color.status_warning }
        binding.heroTitle.setTextColor(ContextCompat.getColor(this, color))
        val background = when (color) { R.color.status_ok -> R.color.status_ok_bg; R.color.status_error -> R.color.status_error_bg; else -> R.color.status_warning_bg }
        binding.heroTitle.setBackgroundColor(ContextCompat.getColor(this, background))
        systemStatusText.text = nequi.warnings.joinToString("\n").ifEmpty { "Revisa el estado de protección y conexión." }
        binding.notificationsChip.text = if (listening) "Notificaciones: escuchando" else "Notificaciones: sin enlace"
        binding.serverChip.text = when { !configured -> "Servidor: sin configurar"; verifiedServer == true -> "Servidor: vinculado"; verifiedServer == false -> "Servidor: verificar"; else -> "Servidor: sin probar" }
        binding.batteryChip.text = if (power.batteryUnrestricted) "Batería: exenta" else "Batería: restringida"
        binding.nequiChip.text = when { nequi.forceStopped || nequi.pushSuspectedAsleep || (nequi.installed && !nequi.enabled) -> "Nequi: atención"; !nequi.installed -> "Nequi: no detectado"; else -> "Nequi: habilitado" }
        binding.notificationStatus.text = if (listening) "✔ Lector de notificaciones conectado" else "✖ Lector de notificaciones sin conexión"
        binding.restrictedStatus.text = "? Ajuste restringido Android 13+: revisa si Android bloquea el permiso"
        binding.restrictedStatus.visibility = if (Build.VERSION.SDK_INT >= 33 && !power.listenerEnabled) View.VISIBLE else View.GONE
        binding.restrictedFix.visibility = binding.restrictedStatus.visibility
        binding.agentBatteryStatus.text = if (power.batteryUnrestricted) "✔ Batería de NequiPay POS: exenta" else "✖ Batería de NequiPay POS: restringida"
        binding.nequiBatteryStatus.text = when (nequi.batteryUnrestricted) { true -> "✔ Batería de Nequi: exenta"; false -> "✖ Batería de Nequi: restringida"; null -> "? Batería de Nequi: verificar en Info de Nequi" }
        binding.daviplataSettings.visibility = if (nequi.daviplataInstalled) View.VISIBLE else View.GONE
        binding.alarmStatus.text = if (power.exactAlarmAllowed) "✔ Alarmas exactas permitidas" else "✖ Alarmas exactas sin permiso"
        binding.alarmStatus.visibility = if (Build.VERSION.SDK_INT >= 31) View.VISIBLE else View.GONE
        binding.alarmFix.visibility = if (Build.VERSION.SDK_INT >= 31 && !power.exactAlarmAllowed) View.VISIBLE else View.GONE
        binding.openNequi.visibility = if (nequi.forceStopped || nequi.pushSuspectedAsleep) View.VISIBLE else View.GONE
        binding.heroAction.text = when { !listening -> "Activar notificaciones"; !configured -> "Vincular servidor"; nequi.forceStopped || nequi.pushSuspectedAsleep -> "Abrir Nequi"; !power.batteryUnrestricted -> "Arreglar batería"; pendingCount > 0 -> "Enviar pendientes"; verifiedServer != true -> "Probar conexión"; else -> "Ver protección" }
        binding.heroAction.setOnClickListener { when { !listening -> openSettings(Intent(Settings.ACTION_NOTIFICATION_LISTENER_SETTINGS)); !configured -> binding.scanQr.performClick(); nequi.forceStopped || nequi.pushSuspectedAsleep -> binding.openNequi.performClick(); !power.batteryUnrestricted -> requestBatteryExemption(); pendingCount > 0 -> syncQueue(false); verifiedServer != true -> testServerConnection(); else -> binding.oemSettings.performClick() } }
        eventsLogText.text = store.getDiagnosticEvents()
    }

    private fun showAppSettingsGuide() {
        val isAndroid13Plus = Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU
        val title = if (isAndroid13Plus) {
            "Android 13+: Desbloquear Lectura de Notificaciones"
        } else {
            "Android ${Build.VERSION.RELEASE}: Mantener Escucha Activa 24/7"
        }
        val body = if (isAndroid13Plus) {
            "Si al intentar activar 'NequiPay POS Agente' en Acceso a Notificaciones aparece 'Configuración restringida':\n\n" +
                "1. Pulsa 'Abrir Info de App' abajo.\n" +
                "2. Toca los tres puntos (⋮) arriba a la derecha.\n" +
                "3. Elige 'Permitir configuración restringida'.\n" +
                "4. Regresa y activa '1. Habilitar Lectura de Notificaciones'."
        } else {
            "En Android 11/12 (especialmente Xiaomi, Samsung o Motorola), el sistema puede dormir el servicio en segundo plano.\n\n" +
                "1. Pulsa 'Abrir Info de App' abajo.\n" +
                "2. Activa 'Inicio automático' (si tu teléfono lo tiene).\n" +
                "3. En 'Batería', elige 'Sin restricciones'.\n" +
                "4. En el botón 1, desactiva y vuelve a activar el permiso de notificaciones si no aparece CONECTADO."
        }
        MaterialAlertDialogBuilder(this)
            .setTitle(title)
            .setMessage(body)
            .setPositiveButton("Abrir Info de App") { _, _ ->
                val intent = Intent(
                    Settings.ACTION_APPLICATION_DETAILS_SETTINGS,
                    Uri.parse("package:$packageName")
                )
                startActivity(intent)
            }
            .setNegativeButton("Cerrar", null)
            .show()
    }

    private fun isNotificationListenerEnabled(): Boolean {
        val component = ComponentName(this, NequiNotificationListenerService::class.java).flattenToString()
        val enabled = Settings.Secure.getString(contentResolver, "enabled_notification_listeners").orEmpty()
        return enabled.split(":").any { it.equals(component, ignoreCase = true) }
    }

    private fun isIgnoringBatteryOptimizations(): Boolean {
        val pm = getSystemService(PowerManager::class.java) ?: return false
        return pm.isIgnoringBatteryOptimizations(packageName)
    }

    private fun hasSmsPermission(): Boolean {
        return ContextCompat.checkSelfPermission(
            this,
            Manifest.permission.RECEIVE_SMS
        ) == PackageManager.PERMISSION_GRANTED
    }

    private fun requestBatteryExemption() {
        if (isIgnoringBatteryOptimizations()) {
            Toast.makeText(this, "La app ya está exenta de ahorro de batería.", Toast.LENGTH_SHORT).show()
            return
        }
        try {
            val intent = Intent(
                Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS,
                Uri.parse("package:$packageName")
            )
            startActivity(intent)
        } catch (_: Exception) {
            startActivity(Intent(Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS))
        }
    }

    private fun showNequiBatteryGuide() {
        val body =
            "En Android 11, el modo ahorro/Doze duerme la app Nequi cuando el celular queda en batería con pantalla apagada.\n\n" +
                "1. Pulsa 'Abrir Info de Nequi' abajo.\n" +
                "2. Toca 'Batería' (o 'Uso de batería') y elige 'Sin restricciones'.\n" +
                "3. Si tu teléfono tiene 'Inicio automático' o 'Datos en segundo plano', déjalos activados para Nequi."
        MaterialAlertDialogBuilder(this)
            .setTitle("Mantener Nequi Despierto con Batería")
            .setMessage(body)
            .setPositiveButton("Abrir Info de Nequi") { _, _ ->
                try {
                    val intent = Intent(
                        Settings.ACTION_APPLICATION_DETAILS_SETTINGS,
                        Uri.parse("package:${NequiNotificationParser.NEQUI_PACKAGE_NAME}")
                    )
                    startActivity(intent)
                } catch (_: Exception) {
                    Toast.makeText(
                        this,
                        "No se encontró Nequi (${NequiNotificationParser.NEQUI_PACKAGE_NAME}) instalado",
                        Toast.LENGTH_LONG
                    ).show()
                }
            }
            .setNegativeButton("Cerrar", null)
            .show()
    }
}
