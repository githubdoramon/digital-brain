package expo.modules.digitalbrainruntime

import android.Manifest
import android.bluetooth.BluetoothAdapter
import android.bluetooth.BluetoothManager
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.PackageManager
import android.os.Build
import android.os.Handler
import android.os.Looper
import androidx.core.content.ContextCompat
import com.mentra.bluetoothsdk.*
import kotlinx.coroutines.*

/** Single native connection owner. All state mutations run on the main looper. */
object RuntimeGlasses {
  private const val PREFS = "digital_brain_glasses"
  private val handler = Handler(Looper.getMainLooper())
  private var sdk: MentraBluetoothSdk? = null
  private var mediaTeardown: Job? = null
  private var generation = 0L
  private var scope = CoroutineScope(SupervisorJob() + Dispatchers.Main.immediate)
  private var context: Context? = null
  private var receiver: BroadcastReceiver? = null
  private var state: MentraBluetoothState? = null
  private var devices = linkedMapOf<String, Device>()
  private var pairDeadline: Runnable? = null
  private var scanSession: ScanSession? = null
  private var forgetting = false
  private var pendingPair: Device? = null
  private var discovery = false
  private var firmwareBusy = false
  private var updateActive = false
  private var updateAvailable: Boolean? = null
  private var updateProgress = 0
  private var updateStatus = "not_checked"
  private var error: String? = null
  private var firmwareError: String? = null
  private var manualLightUntil = 0L
  private val trail = ArrayDeque<Map<String, Any?>>()

  private fun prefs(c: Context) = c.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
  private suspend fun sendLedLight(c: Context, source: LedSource, pattern: GlassesLightPattern, color: RgbLedColor): Map<String, Any> {
    val attempt = GlassesLedDiagnostics.start(c, source, color.value, pattern)
    val owner = sdk
    val current = generation
    if (owner == null || !alertsReady()) {
      GlassesLedDiagnostics.record(c, attempt, source, LedResult.UNAVAILABLE)
      return mapOf("attempt" to attempt, "sent" to false)
    }
    val started = android.os.SystemClock.elapsedRealtime()
    val result = try {
      val response = withTimeout(5000) {
        owner.rgbLedControl(RgbLedRequest("light-${java.util.UUID.randomUUID()}", null,
          RgbLedAction.ON, color,
          pattern.onMs, pattern.offMs, pattern.count))
      }
      if (response.state == "success") LedResult.RESPONSE_SUCCESS else LedResult.RESPONSE_ERROR
    } catch (_: TimeoutCancellationException) { LedResult.RESPONSE_TIMEOUT }
    catch (_: Exception) { LedResult.DISPATCH_FAILED }
    GlassesLedDiagnostics.record(c, attempt, source, result, android.os.SystemClock.elapsedRealtime() - started)
    return mapOf("attempt" to attempt, "sent" to (current == generation && result in setOf(LedResult.RESPONSE_SUCCESS, LedResult.RESPONSE_TIMEOUT)))
  }
  fun feedbackWake(onRequested: () -> Unit, onFailure: () -> Unit) {
    val c = context
    if (c == null) { onFailure(); return }
    val current = generation
    scope.launch {
      if (android.os.SystemClock.elapsedRealtime() < manualLightUntil) {
        val attempt = GlassesLedDiagnostics.start(c, LedSource.WAKE, RgbLedColor.GREEN.value, GlassesLightPattern.QUICK)
        GlassesLedDiagnostics.record(c, attempt, LedSource.WAKE, LedResult.SUPPRESSED_FOR_TEST)
        return@launch
      }
      onRequested()
      GlassesAlertPlayback.feedback(c, GlassesFeedbackSound.WAKE)
      val result = sendLedLight(c, LedSource.WAKE, GlassesLightPattern.QUICK, RgbLedColor.GREEN)
      if (current == generation && result["sent"] != true) onFailure()
    }
  }
  internal fun feedbackCommandAccepted(eligible: () -> Boolean) {
    val c = context ?: return
    val current = generation
    scope.launch {
      if (generation == current && eligible()) {
        GlassesAlertPlayback.feedback(c, GlassesFeedbackSound.COMMAND)
        sendLedLight(c, LedSource.COMMAND, GlassesLightPattern.QUICK, RgbLedColor.ORANGE)
      }
    }
  }
  suspend fun testLight(c: Context, colorKey: String, patternKey: String): Map<String, Any> {
    val pattern = GlassesLightPattern.parse(patternKey)
    val color = GlassesLightPattern.color(colorKey)
    // Keep automatic wake feedback from changing the observed test color; capture itself continues.
    manualLightUntil = android.os.SystemClock.elapsedRealtime() + 30_000
    return sendLedLight(c, LedSource.TEST_CUSTOM, pattern, color)
  }
  fun endLightTest() { manualLightUntil = 0L }
  internal suspend fun takeWakePhoto(requestId: String): GlassesCommandOutcome {
    if (!alertsReady()) return GlassesCommandOutcome.CANCELLED
    val owner = sdk ?: return GlassesCommandOutcome.CANCELLED
    val listeningGeneration = GlassesListening.commandFeedbackGeneration ?: return GlassesCommandOutcome.CANCELLED
    val warmRequestId = "warm-$requestId"
    fun eligible() = sdk === owner && alertsReady() &&
      GlassesListening.commandFeedbackGeneration == listeningGeneration &&
      context?.let { signedIn(it) && enabled(it) } == true
    return try {
      // A prepared camera uses the glasses' own exposure-time snap, without cold-start prep clicks.
      val prepared = try {
        withTimeout(8000) {
          owner.warmUpCamera(requestId = warmRequestId, size = PhotoSize.MAX, mode = PhotoMode.PHOTO,
            exposureTimeNs = null, durationMs = 15_000, zsl = true, mfnr = true).state == "ready"
        }
      } catch (_: Exception) { false }
      if (!eligible()) return GlassesCommandOutcome.CANCELLED
      record("photo_camera_warmup", if (prepared) "ready" else "unavailable")
      // Older firmware without warm-up still captures silently instead of introducing prep sounds.
      val response = withTimeout(10_000) {
        owner.uploadPhoto(PhotoRequest(requestId = requestId, size = PhotoSize.MAX,
          webhookUrl = "", save = true, sound = prepared, compress = PhotoCompression.NONE,
          zsl = true, mfnr = true, transferMethod = "direct"))
      }
      if (response.response.state == "success") GlassesCommandOutcome.ACCEPTED else GlassesCommandOutcome.FAILED
    } catch (_: Exception) { GlassesCommandOutcome.UNKNOWN }
    finally {
      runCatching { owner.stopCameraWarmUp(warmRequestId) }
      scheduleMediaSync()
    }
  }

  fun signedIn(c: Context) = prefs(c).getBoolean("signed_in", false)
  fun enabled(c: Context) = RuntimeFeature.GLASSES in DigitalBrainRuntime.owners(c)
  fun permitted(c: Context): Boolean = if (Build.VERSION.SDK_INT >= 31) {
    listOf(Manifest.permission.BLUETOOTH_CONNECT, Manifest.permission.BLUETOOTH_SCAN).all {
      ContextCompat.checkSelfPermission(c, it) == PackageManager.PERMISSION_GRANTED
    }
  } else ContextCompat.checkSelfPermission(c, Manifest.permission.ACCESS_FINE_LOCATION) == PackageManager.PERMISSION_GRANTED
  private fun bluetoothOn(c: Context) = permitted(c) &&
    c.getSystemService(BluetoothManager::class.java)?.adapter?.isEnabled == true

  fun setSignedIn(c: Context, value: Boolean) {
    check(prefs(c).edit().putBoolean("signed_in", value).commit())
    if (!value) stop()
    DigitalBrainRuntime.refresh(c, allowStart = value)
    if (value && DigitalBrainRuntime.activityVisible) GlassesListening.resumeForeground(c)
  }

  fun start(c: Context) {
    if (mediaTeardown != null || sdk != null || !enabled(c) || !signedIn(c) || !permitted(c)) return
    val runtimeContext = c.applicationContext
    context = runtimeContext
    updateActive = prefs(c).getBoolean("update_active", false)
    scope = CoroutineScope(SupervisorJob() + Dispatchers.Main.immediate)
    val sessionGeneration = ++generation
    sdk = MentraBluetoothSdk.create(c, MentraBluetoothSdkConfig(analytics = BluetoothSdkAnalyticsConfig.disabled()),
      object : MentraBluetoothSdkListener {
        override fun onStateChanged(value: MentraBluetoothState) { if (generation == sessionGeneration) onState(value) }
        override fun onError(value: BluetoothError) {
          if (generation != sessionGeneration) return
          record("sdk_error", value.code)
          val failedPair = pendingPair
          if (value.code == "pair_failure" && failedPair != null) {
            // Let the SDK finish handling the failure before replacing its connection.
            handler.post {
              if (generation == sessionGeneration && pendingPair === failedPair) failPair("Could not pair. Try pairing again.")
            }
          }
        }
        override fun onMicPcm(event: MicPcmEvent) { if (generation == sessionGeneration) { GlassesRecording.pcm(event); GlassesListening.pcm(event) } }
        override fun onSpeakingStatus(event: SpeakingStatusEvent) { if (generation == sessionGeneration) GlassesListening.speaking(event.speaking) }
        override fun onVoiceActivityDetectionStatus(event: VoiceActivityDetectionStatusEvent) { if (generation == sessionGeneration) GlassesListening.vadStatus(event.voiceActivityDetectionEnabled) }
        override fun onPhotoStatus(event: PhotoStatusEvent) { if (generation == sessionGeneration) scheduleMediaSync() }
        override fun onVideoRecordingStatus(event: VideoRecordingStatusEvent) { if (generation == sessionGeneration) scheduleMediaSync() }
        override fun onButtonPress(event: ButtonPressEvent) { if (generation == sessionGeneration && event.pressType == "short") scheduleMediaSync() }
        override fun onOtaStatus(event: OtaStatusEvent) {
          if (generation != sessionGeneration) return
          updateProgress = event.overallPercent.coerceIn(0, 100)
          updateStatus = event.status
          updateActive = event.status !in setOf("complete", "failed", "idle", "up_to_date")
          context?.let { prefs(it).edit().putBoolean("update_active", updateActive).apply() }
          record("firmware_progress", event.status)
          if (!updateActive) {
            firmwareError = if (event.status == "failed") "Glasses reported an update failure" else null
            if (event.status == "complete") updateAvailable = false
          }
        }
      })
    // Restore only our explicitly selected pair. SDK store defaults are session-local.
    sdk?.setDefaultDevice(savedDevice(c))
    receiver = object : BroadcastReceiver() {
      override fun onReceive(c: Context, intent: Intent) {
        if (generation != sessionGeneration || sdk == null) return
        when (intent.getIntExtra(BluetoothAdapter.EXTRA_STATE, -1)) {
          BluetoothAdapter.STATE_ON -> resumeSavedConnection()
          BluetoothAdapter.STATE_OFF -> {
            stopDiscovery()
            clearPendingPair()
            devices.clear()
            error = null
            record("bluetooth_off")
          }
        }
      }
    }.also {
      // Android registrations belong to the registering Context, including during service teardown.
      ContextCompat.registerReceiver(runtimeContext, it, IntentFilter(BluetoothAdapter.ACTION_STATE_CHANGED), ContextCompat.RECEIVER_EXPORTED)
    }
    record("runtime_started")
    resumeSavedConnection()
    GlassesAlertNotificationListenerService.refreshSettings()
  }

  fun stop() {
    GlassesListening.runtimeStopped()
    GlassesRecording.stop(GlassesRecordingStop.RUNTIME_STOPPED)
    context?.let { GlassesMediaWorker.cancel(it) }
    GlassesAlertPlayback.stop()
    GlassesAlertNotificationListenerService.refreshSettings()
    if (sdk == null && receiver == null) return
    val old = sdk
    generation++
    sdk = null // Ignore synchronous/late state callbacks from teardown.
    stopDiscovery()
    clearPendingPair()
    scope.cancel()
    mediaDebounce?.let(handler::removeCallbacks); mediaDebounce = null
    val registeredReceiver = receiver
    receiver = null // Claim cleanup before unregistering; a repeated stop has nothing to unregister.
    registeredReceiver?.let {
      try { context?.unregisterReceiver(it) }
      catch (_: IllegalArgumentException) {
        // Finish SDK cleanup even if a registration was already removed by Android.
        record("receiver_cleanup_failed", "not_registered")
      }
    }
    val c = context
    val mediaPrefs = c?.getSharedPreferences("glasses_media_status", Context.MODE_PRIVATE)
    if (old != null && c != null && mediaPrefs?.getString("owned_hotspot", null) != null) {
      // Give our hotspot a bounded shutdown before closing BLE. A rapid re-enable waits
      // for this old SDK to close so it cannot tear down the new connection owner.
      mediaTeardown = CoroutineScope(SupervisorJob() + Dispatchers.Main).launch {
        try {
          withTimeout(3000) {
            while (true) {
              try {
                old.setHotspotState(false)
                mediaPrefs.edit().remove("owned_hotspot").commit()
                break
              } catch (e: CancellationException) { throw e }
              catch (_: Exception) { delay(250) }
            }
          }
        } catch (_: Exception) { /* Persist ownership for cleanup on the next ready connection. */ }
        finally {
          old.stopScan(); old.disconnect(); old.close()
          mediaTeardown = null
          start(c)
        }
      }
    } else { old?.stopScan(); old?.disconnect(); old?.close() }
    state = null; firmwareBusy = false
    // Preserve an in-flight OTA marker across service restart; glasses own installation.
    context?.let { prefs(it).edit().putBoolean("update_active", updateActive).apply() }
    record("runtime_stopped")
  }

  private fun onState(value: MentraBluetoothState) {
    if (sdk == null) return
    val wasReady = state?.glasses?.ready == true
    state = value
    if (!alertsReady()) {
      GlassesListening.pause()
      GlassesRecording.stop(GlassesRecordingStop.DISCONNECTED)
      GlassesAlertPlayback.stop()
    }
    GlassesAlertNotificationListenerService.connectionChanged()
    context?.let { GlassesListening.reconcile(it) }
    if (value.glasses.ready && !wasReady) {
      val pair = pendingPair
      clearPendingPair()
      if (pair != null) {
        context?.let { c -> check(prefs(c).edit().putString("name", pair.name).putString("address", pair.address).commit()) }
      }
      error = null
      record("connected_ready")
      context?.let { GlassesMediaWorker.enqueue(it) }
      if (updateActive) reconcileUpdate() else checkFirmware()
    } else if (wasReady && !value.glasses.ready) {
      updateAvailable = null
      record("disconnected")
    }
  }

  private fun savedDevice(c: Context): Device? {
    val name = prefs(c).getString("name", null) ?: return null
    return Device(DeviceModel.MENTRA_LIVE, name, prefs(c).getString("address", null))
  }

  fun scan() {
    check(!updateActive) { "Wait for the firmware update to finish" }
    check(!forgetting && pendingPair == null && !discovery) { "Wait for the current glasses operation to finish" }
    check(requireNotNull(context).let(::bluetoothOn)) { "Turn on Bluetooth and grant Nearby devices access" }
    val owner = checkNotNull(sdk) { "Enable Glasses first" }
    discovery = true
    devices.clear()
    record("scan_started")
    try {
      // The SDK treats discovery as a separate session. Resume the saved link after it ends.
      owner.cancelConnectionAttempt()
      scanSession = owner.scan(DeviceModel.MENTRA_LIVE, object : ScanCallback {
        override fun onResults(devices: List<Device>) {
          if (sdk !== owner || !discovery) return
          devices.forEach { RuntimeGlasses.devices[it.id] = it }
        }

        override fun onComplete(devices: List<Device>) {
          if (sdk !== owner || !discovery) return
          discovery = false
          scanSession = null
          record("scan_finished")
          resumeSavedConnection()
        }
      }, 15_000L)
    } catch (e: Exception) {
      discovery = false
      resumeSavedConnection()
      throw e
    }
  }

  private fun stopDiscovery() {
    discovery = false
    val session = scanSession
    scanSession = null
    session?.stop()
  }

  fun select(id: String) {
    check(!updateActive) { "Wait for the firmware update to finish" }
    check(!forgetting && pendingPair == null) { "Wait for the current glasses operation to finish" }
    val owner = checkNotNull(sdk) { "Enable Glasses first" }
    val device = requireNotNull(devices[id]) { "Scan again to select these glasses" }
    stopDiscovery()
    devices.clear()
    pendingPair = device
    error = null
    record("pair_selected")
    pairDeadline = Runnable {
      if (sdk === owner && pendingPair === device) failPair("Pairing timed out. Try pairing again.")
    }.also { handler.postDelayed(it, 45_000L) }
    try {
      owner.connect(device, ConnectOptions(saveAsDefault = false))
    } catch (e: Exception) {
      failPair("Could not pair. Try pairing again.")
      throw e
    }
  }

  fun connectNow() {
    if (state?.glasses?.connection == GlassesConnectionState.CONNECTING) return
    resumeSavedConnection()
  }

  // Kick off a saved connection when the host becomes eligible. The SDK owns link-loss recovery.
  private fun resumeSavedConnection() {
    val c = context ?: return
    val owner = sdk ?: return
    if (!enabled(c) || !signedIn(c) || !bluetoothOn(c) || discovery || forgetting ||
        pendingPair != null || state?.glasses?.ready == true || savedDevice(c) == null) return
    try {
      owner.connectDefault(ConnectOptions(cancelExistingConnectionAttempt = false))
      record("saved_connection_started")
    } catch (e: Exception) {
      error = "Could not start the glasses connection."
      record("connection_start_failed", e.javaClass.simpleName)
    }
  }

  private fun clearPendingPair() {
    pairDeadline?.let(handler::removeCallbacks)
    pairDeadline = null
    pendingPair = null
  }

  private fun failPair(message: String) {
    clearPendingPair()
    sdk?.cancelConnectionAttempt()
    error = message
    record("pair_failed")
    resumeSavedConnection()
  }

  suspend fun forget(c: Context) {
    check(!updateActive) { "Wait for the firmware update to finish" }
    check(!forgetting) { "Already forgetting glasses" }
    forgetting = true
    try {
      check(prefs(c).edit().remove("name").remove("address").commit())
      clearPendingPair()
      stopDiscovery()
      sdk?.unpair()
      devices.clear()
      updateAvailable = null
      error = null
      record("pair_forgotten")
    } finally {
      forgetting = false
    }
  }

  fun checkFirmware() {
    if (updateActive && state?.glasses?.ready == true) { reconcileUpdate(); return }
    if (firmwareBusy || state?.glasses?.ready != true) return
    firmwareBusy = true; firmwareError = null; updateStatus = "checking"
    val current = sdk ?: return
    scope.launch {
      try {
        val available = withContext(Dispatchers.IO) { current.requestVersionInfo(); current.checkForOtaUpdate() }
        updateAvailable = available; updateStatus = if (available) "available" else "up_to_date"
        record("firmware_checked", updateStatus)
        if (available) notifyUpdate()
      } catch (e: CancellationException) { throw e }
      catch (e: Exception) {
        updateStatus = "check_failed"; firmwareError = "Firmware check failed: ${e.javaClass.simpleName}"
        record("firmware_check_failed")
      } finally { if (sdk === current) firmwareBusy = false }
    }
  }

  suspend fun update() {
    check(updateAvailable == true && state?.glasses?.ready == true && !updateActive && !firmwareBusy) { "Connect and check for an update first" }
    val current = requireNotNull(sdk)
    GlassesRecording.stop(GlassesRecordingStop.DISCONNECTED)
    updateActive = true; updateStatus = "starting"; firmwareError = null
    GlassesListening.pause()
    GlassesAlertPlayback.stop()
    context?.let { prefs(it).edit().putBoolean("update_active", true).apply() }
    try {
      val ack = withContext(Dispatchers.IO) { current.startOtaUpdate() }
      check(ack.values["status"] != "failed" && ack.values["accepted"] != false) { "Glasses rejected the firmware update" }
      record("firmware_started")
    } catch (e: Exception) {
      updateActive = false; context?.let { prefs(it).edit().putBoolean("update_active", false).apply() }; updateStatus = "failed"; firmwareError = "Could not start update: ${e.javaClass.simpleName}"
      throw e
    }
  }

  private fun reconcileUpdate() {
    val current = sdk ?: return
    scope.launch {
      try {
        val result = withContext(Dispatchers.IO) { current.sendOtaQueryStatus() }
        val status = result.status ?: "unknown"
        updateStatus = status
        updateActive = status !in setOf("complete", "failed", "idle", "up_to_date", "no_update", "available")
        context?.let { prefs(it).edit().putBoolean("update_active", updateActive).apply() }
        if (!updateActive) checkFirmware()
      } catch (e: CancellationException) { throw e }
      catch (_: Exception) { firmwareError = "Could not recover update status. Use Check for update to retry." }
    }
  }

  suspend fun scanWifi(): List<Map<String, Any>> {
    check(state?.glasses?.ready == true && !updateActive) { "Connect glasses before scanning Wi-Fi" }
    val current = requireNotNull(sdk)
    val scanGeneration = generation
    val networks = withContext(Dispatchers.IO) { current.requestWifiScan() }
    check(sdk === current && generation == scanGeneration && state?.glasses?.ready == true) { "Glasses disconnected during Wi-Fi scan. Reconnect and retry." }
    record("wifi_scanned")
    return networks.filter { it.ssid.isNotBlank() }
      .sortedByDescending { it.signalStrength }
      .distinctBy { it.ssid }
      .map { mapOf("ssid" to it.ssid, "requiresPassword" to it.requiresPassword, "signalStrength" to it.signalStrength) }
  }

  suspend fun configureWifi(ssid: String, password: String) {
    check(state?.glasses?.ready == true && !updateActive) { "Connect glasses before configuring Wi-Fi" }
    require(ssid.isNotBlank()) { "Enter the Wi-Fi network name" }
    withContext(Dispatchers.IO) { requireNotNull(sdk).sendWifiCredentials(ssid, password) }
    record("wifi_configured")
  }

  private fun notifyUpdate() {
    val c = context ?: return
    val manager = c.getSystemService(android.app.NotificationManager::class.java)
    manager.createNotificationChannel(android.app.NotificationChannel("glasses_updates", "Glasses updates", android.app.NotificationManager.IMPORTANCE_DEFAULT))
    val intent = c.packageManager.getLaunchIntentForPackage(c.packageName) ?: return
    val pending = android.app.PendingIntent.getActivity(c, 4313, intent, android.app.PendingIntent.FLAG_UPDATE_CURRENT or android.app.PendingIntent.FLAG_IMMUTABLE)
    try { manager.notify(4313, androidx.core.app.NotificationCompat.Builder(c, "glasses_updates")
      .setSmallIcon(android.R.drawable.stat_sys_download).setContentTitle("Glasses update available")
      .setContentText("Open Settings → Glasses to review and install.").setContentIntent(pending).setAutoCancel(true).build()) }
    catch (_: SecurityException) { /* Availability remains visible in Settings without notification permission. */ }
  }

  private fun record(event: String, detail: String? = null) {
    if (trail.size >= 100) trail.removeFirst()
    trail.addLast(mapOf("atMs" to System.currentTimeMillis(), "event" to event, "detail" to detail))
  }

  private var mediaDebounce: Runnable? = null
  private fun scheduleMediaSync() {
    mediaDebounce?.let(handler::removeCallbacks)
    mediaDebounce = Runnable {
      mediaDebounce = null
      context?.let { if (alertsReady()) GlassesMediaWorker.enqueue(it) }
    }.also { handler.postDelayed(it, 5000) }
  }
  fun mediaDevice(): GlassesMediaDevice? {
    if (!alertsReady()) return null
    val glasses = state?.glasses as? GlassesRuntimeState.Connected ?: return null
    val c = context ?: return null
    val identity = prefs(c).getString("address", null) ?: prefs(c).getString("name", null) ?: return null
    return GlassesMediaDevice(sdk!!, GlassesMediaStore.hash(identity), (glasses.wifi as? WifiStatus.Connected)?.localIp, glasses.hotspot)
  }
  fun setListeningMic(enabled: Boolean) {
    if (enabled) check(alertsReady()) { "Connect glasses to listen" }
    sdk?.setVoiceActivityDetectionEnabled(enabled)
    sdk?.setMicState(enabled, useGlassesMic = true, sendTranscript = false, sendLc3Data = false)
  }
  fun setRecordingMic(enabled: Boolean) {
    if (enabled) check(alertsReady()) { "Glasses microphone is unavailable" }
    if (enabled) sdk?.setVoiceActivityDetectionEnabled(false)
    sdk?.setMicState(enabled, useGlassesMic = true, sendTranscript = false, sendLc3Data = false)
  }
  fun alertsReady() = sdk != null && state?.glasses?.ready == true && !updateActive
  fun alertAudioNames(c: Context): Set<String> = setOfNotNull(
    (state?.glasses as? GlassesRuntimeState.Connected)?.device?.bluetoothName,
    prefs(c).getString("name", null)
  ).map { it.trim() }.filter { it.isNotEmpty() }.toSet()

  fun snapshot(c: Context): Map<String, Any?> {
    val glasses = state?.glasses as? GlassesRuntimeState.Connected
    val wifi = glasses?.wifi as? WifiStatus.Connected
    val audioSetup = when {
      glasses?.ready != true || updateActive -> "idle"
      GlassesAlertSettings.audioDevice(c) != null -> "connected"
      else -> when (sdk?.getAudioSetupState()) {
        "connecting" -> "connecting"
        else -> "needs_user"
      }
    }
    return mapOf(
      "wifi" to mapOf("connected" to (wifi != null), "ssid" to wifi?.ssid, "address" to wifi?.localIp),
      "hotspotEnabled" to (glasses?.hotspot is HotspotStatus.Enabled),
      "media" to GlassesMediaStore.status(c),
      "enabled" to enabled(c), "signedIn" to signedIn(c), "running" to (sdk != null),
      "savedName" to prefs(c).getString("name", null),
      "connection" to (if (pendingPair != null) "connecting" else state?.glasses?.connection?.value ?: "disconnected"),
      "ready" to (state?.glasses?.ready == true), "bluetoothOn" to bluetoothOn(c), "permitted" to permitted(c),
      "battery" to glasses?.battery?.level, "firmwareVersion" to glasses?.firmware?.version,
      "firmwareSource" to glasses?.firmware?.source?.name, "appVersion" to glasses?.firmware?.appVersion,
      "scanning" to discovery, "devices" to devices.values.map { mapOf("id" to it.id, "name" to it.name) },
      "pairingState" to (sdk?.getPairingState() ?: "normal"),
      "audioSetup" to audioSetup,
      "updateAvailable" to updateAvailable, "updateActive" to updateActive, "updateProgress" to updateProgress,
      "updateStatus" to updateStatus, "firmwareBusy" to firmwareBusy,
      "error" to error, "firmwareError" to firmwareError,
    )
  }
  fun diagnostics(c: Context): Map<String, Any?> = snapshot(c).filterKeys { it !in setOf("savedName", "devices", "wifi") } +
    mapOf("ledFeedback" to GlassesLedDiagnostics.events(c), "listening" to GlassesListening.diagnostics(),
      "speechPlayback" to GlassesAlertPlayback.speechDiagnostics(),
      "audioPlayback" to GlassesAlertPlayback.playbackDiagnostics(),
      "replyTest" to GlassesReplyTest.diagnostics(),
      "recording" to GlassesRecording.diagnostics(), "events" to trail.toList(), "energy" to RuntimeEnergyDiagnostics.sample(c),
      // UI status may contain SDK-provided error text. Export structured media events instead.
      "media" to GlassesMediaStore.status(c).filterKeys { it in setOf("pending", "transport") })
}
