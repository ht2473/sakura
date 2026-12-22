package ru.sakura.mobile.wear

import android.Manifest
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.PackageManager
import android.hardware.Sensor
import android.hardware.SensorEvent
import android.hardware.SensorEventListener
import android.hardware.SensorManager
import android.os.BatteryManager
import android.os.Bundle
import android.os.SystemClock
import android.util.Log
import android.view.KeyEvent
import android.view.View
import android.view.ViewGroup
import android.widget.FrameLayout
import androidx.activity.ComponentActivity
import androidx.activity.OnBackPressedCallback
import androidx.core.content.ContextCompat
import androidx.lifecycle.lifecycleScope
import androidx.wear.ambient.AmbientLifecycleObserver
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

/**
 * Monolithic SakuraOS Home Launcher Activity (CATEGORY_HOME).
 * - Full-screen OpenGL ES 3.0 3D Orb (60 FPS active / 1 fpm AoD via AmbientLifecycleObserver)
 * - Central focus-locked orb controller (0 ms Double Pinch response, no Activity transitions)
 * - Smart mic routing (AT_DESK -> PC mic, AWAY -> Watch/Headset mic)
 * - Bottom physical button (KEYCODE_BACK): single tap cycles mic route, double tap opens Mir Pay
 */
class SakuraHomeActivity : ComponentActivity(), SensorEventListener, SakuraLinkClient.Listener {

  private lateinit var glView: SakuraGlSurfaceView
  private lateinit var orbFocusView: View
  private lateinit var hudOverlay: SakuraHudOverlay
  private lateinit var audioRecorder: SakuraWatchAudioRecorder
  private lateinit var ambientObserver: AmbientLifecycleObserver

  private var sensorManager: SensorManager? = null
  private var batteryReceiverRegistered = false
  private var timeTickRegistered = false
  private var pinchReceiverRegistered = false

  private var coreState: CoreState = CoreState.IDLE
  private var micRouteMode: MicRouteMode = MicRouteMode.AUTO
  private var remoteWakeId: String? = null
  private var activeMicTarget: String? = null
  private var replyText: String = ""
  private var isSystemAmbient = false
  private var isSoftAod = false

  private var inactivityJob: Job? = null
  private var replyDismissJob: Job? = null
  private var listeningTimeoutJob: Job? = null
  private var backSingleTapJob: Job? = null
  private var turnSeq = 0L

  private var lastPinchAtMs = 0L
  private var lastBackDownMs = 0L
  private var lastBackEventMs = 0L
  private var stepsDayBaseline = -1
  private var stepsDayKey = ""

  private val dayKeyFormat = SimpleDateFormat("yyyy-MM-dd", Locale.US)

  private val batteryReceiver = object : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
      updateWatchBattery(intent)
      renderState()
    }
  }

  private val timeTickReceiver = object : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
      if (isSystemAmbient || isSoftAod) {
        hudOverlay.updateClock()
        glView.requestRender()
      } else {
        hudOverlay.updateClock()
      }
    }
  }

  private val pinchReceiver = object : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
      if (intent.action == SakuraLinkClient.ACTION_DOUBLE_PINCH) {
        handlePinchOrTap("imu_pinch")
      }
    }
  }

  private val ambientCallback = object : AmbientLifecycleObserver.AmbientLifecycleCallback {
    override fun onEnterAmbient(ambientDetails: AmbientLifecycleObserver.AmbientDetails) {
      Log.i(TAG, "AmbientLifecycle: onEnterAmbient")
      isSystemAmbient = true
      inactivityJob?.cancel()
      unregisterHeartRateSensor()
      glView.setActiveRenderMode(false)
      renderState()
    }

    override fun onUpdateAmbient() {
      hudOverlay.updateClock()
      glView.requestRender()
    }

    override fun onExitAmbient() {
      Log.i(TAG, "AmbientLifecycle: onExitAmbient")
      isSystemAmbient = false
      isSoftAod = false
      if (isForegroundActive) registerHeartRateSensor()
      glView.setActiveRenderMode(true)
      ensureOrbFocus("exit_ambient")
      resetInactivityTimer()
      renderState()
    }
  }

  override fun onCreate(savedInstanceState: Bundle?) {
    super.onCreate(savedInstanceState)
    isForegroundActive = true

    val prefs = getSharedPreferences(SakuraLinkClient.PREFS_NAME, MODE_PRIVATE)
    micRouteMode = MicRouteMode.fromPref(prefs.getString(SakuraLinkClient.KEY_MIC_ROUTE, MicRouteMode.AUTO.prefValue))
    stepsDayKey = prefs.getString(SakuraLinkClient.KEY_STEPS_DAY, "").orEmpty()
    stepsDayBaseline = prefs.getInt(SakuraLinkClient.KEY_STEPS_BASELINE, -1)

    SakuraLinkClient.hydrateFromPrefs(applicationContext)
    SakuraLinkClient.addListener(this)

    buildUiHierarchy()

    ambientObserver = AmbientLifecycleObserver(this, ambientCallback)
    lifecycle.addObserver(ambientObserver)

    audioRecorder = SakuraWatchAudioRecorder(
      context = this,
      scope = lifecycleScope,
      onAmplitude = { level ->
        glView.renderer.setAudioLevel(if (coreState == CoreState.LISTENING) level else null)
      },
      onAutoSilenceStop = {
        if (coreState == CoreState.LISTENING && audioRecorder.isRecording()) {
          finishWatchRecordingAndSend()
        }
      }
    )

    onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
      override fun handleOnBackPressed() {
        handleBottomButtonPress()
      }
    })

    registerReceiversAndSensors()
    requestMissingPermissions()

    startLinkServiceIfPermitted()

    lifecycleScope.launch {
      while (isActive) {
        if (isForegroundActive && !isSystemAmbient && !isSoftAod) {
          hudOverlay.updateClock()
        }
        delay(1_000L)
      }
    }

    ensureOrbFocus("onCreate")
    resetInactivityTimer()
    renderState()
    maybeStartLocalMicFromIntent(intent)

  }

  private fun buildUiHierarchy() {
    val root = FrameLayout(this).apply {
      setBackgroundColor(android.graphics.Color.BLACK)
      isFocusable = false
      isFocusableInTouchMode = false
    }

    glView = SakuraGlSurfaceView(this)
    root.addView(
      glView,
      FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT)
    )

    // Single system focus owner for Universal Gestures Double Pinch & orb tap
    orbFocusView = View(this).apply {
      isFocusable = true
      isFocusableInTouchMode = true
      isClickable = true
      isLongClickable = true
      defaultFocusHighlightEnabled = false
      contentDescription = "Сакура. Удерживайте для жестов, телефона и приложений"
      setOnLongClickListener {
        openSettingsMenu()
        true
      }
      setOnClickListener {
        handlePinchOrTap("orb_click")
      }
      setOnKeyListener { _, keyCode, event ->
        if (keyCode == KeyEvent.KEYCODE_DPAD_CENTER || keyCode == KeyEvent.KEYCODE_ENTER) {
          if (event.action == KeyEvent.ACTION_UP) {
            handlePinchOrTap("dpad_center")
          }
          true
        } else {
          false
        }
      }
    }
    root.addView(
      orbFocusView,
      FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT)
    )

    hudOverlay = SakuraHudOverlay(this)
    root.addView(
      hudOverlay,
      FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT)
    )

    setContentView(root)
  }

  private fun ensureOrbFocus(reason: String) {
    if (!::orbFocusView.isInitialized) return
    val hasFocusBefore = orbFocusView.hasFocus()
    val ok = if (hasFocusBefore) true else orbFocusView.requestFocus()
    Log.i(TAG, "orbFocusView focus($reason): hadFocus=$hasFocusBefore hasFocusNow=${orbFocusView.hasFocus()} ok=$ok")
  }

  override fun onWindowFocusChanged(hasFocus: Boolean) {
    super.onWindowFocusChanged(hasFocus)
    if (hasFocus) {
      ensureOrbFocus("windowFocus")
    }
  }

  override fun onNewIntent(intent: Intent) {
    super.onNewIntent(intent)
    setIntent(intent)
    wakeFromSoftAod()
    ensureOrbFocus("onNewIntent")
    maybeStartLocalMicFromIntent(intent)
  }

  override fun onKeyDown(keyCode: Int, event: KeyEvent): Boolean {
    if (keyCode == KeyEvent.KEYCODE_DPAD_CENTER || keyCode == KeyEvent.KEYCODE_ENTER) {
      if (event.repeatCount == 0) {
        handlePinchOrTap("key_center")
      }
      return true
    }
    if (keyCode == KeyEvent.KEYCODE_BACK) {
      if (event.repeatCount == 0) {
        handleBottomButtonPress()
      }
      return true
    }
    return super.onKeyDown(keyCode, event)
  }

  private fun handlePinchOrTap(source: String) {
    val now = SystemClock.elapsedRealtime()
    if (now - lastPinchAtMs < 700L) {
      Log.d(TAG, "Pinch debounced ($source)")
      return
    }
    lastPinchAtMs = now
    wakeFromSoftAod()
    ensureOrbFocus(source)

    Log.i(TAG, "Pinch/Tap activated ($source) state=$coreState")

    // 1. Second pinch while recording -> stop & send UserContextEnvelope
    if (coreState == CoreState.LISTENING) {
      listeningTimeoutJob?.cancel()
      if (audioRecorder.isRecording()) {
        SakuraGestureDispatcher.vibrateShort(this, 30L)
        finishWatchRecordingAndSend()
      } else {
        turnSeq++
        setCoreState(CoreState.IDLE)
      }
      return
    }

    // 2. Tap while THINKING -> ignore so we never start a parallel recording over an active turn
    if (coreState == CoreState.THINKING) {
      Log.d(TAG, "Ignoring tap while THINKING ($source); use bottom button to cancel")
      return
    }

    // 3. Pinch during speaking / reply card -> immediate barge-in: stop TTS and start mic right away
    if (coreState == CoreState.SPEAKING || replyText.isNotBlank()) {
      val wasSpeaking = coreState == CoreState.SPEAKING
      turnSeq++
      listeningTimeoutJob?.cancel()
      replyDismissJob?.cancel()
      replyText = ""
      if (wasSpeaking) {
        lifecycleScope.launch(Dispatchers.IO) {
          SakuraLinkClient.sendTtsStop()
        }
      }
      // Fall through to immediately start the active microphone
    }

    // Remote capture has two phases: the phone receives the request, then the selected device confirms.
    SakuraGestureDispatcher.vibrateShort(this, 35L)
    val myTurn = ++turnSeq
    val telemetry = SakuraLinkClient.latestTelemetry
    val effectiveMic = telemetry.resolveEffectiveMic(micRouteMode, now)
    Log.i(
      TAG,
      "Mic routing resolved: mode=${micRouteMode.prefValue} effective=$effectiveMic " +
        "pcOnline=${telemetry.pcOnline} pcPresence=${telemetry.pcPresence} walking=${telemetry.isWalking(now)}"
    )

    listeningTimeoutJob?.cancel()
    replyDismissJob?.cancel()
    replyText = ""
    val routeMode = micRouteMode
    activeMicTarget = effectiveMic
    setCoreState(if (effectiveMic == "watch") CoreState.LISTENING else CoreState.THINKING)

    when (effectiveMic) {
      "pc", "phone" -> {
        val env = SakuraGestureDispatcher.buildUserContextEnvelope(
          telemetry = telemetry,
          triggerType = "pinch_gesture",
          preferredReplyDevice = effectiveMic
        )
        val reqId = SakuraLinkClient.nextRequestId("pinch")
        remoteWakeId = reqId
        lifecycleScope.launch {
          val acked = withContext(Dispatchers.IO) {
            SakuraLinkClient.sendPinchWakeWithAck("watch_pinch", effectiveMic, routeMode, env, reqId, 3_500L)
          }
          if (turnSeq != myTurn) return@launch
          if (!acked) {
            if (remoteWakeId == reqId && coreState == CoreState.THINKING) showErrorFeedback("Нет подтверждения от телефона")
          } else if (remoteWakeId == reqId && coreState == CoreState.THINKING) {
            scheduleListeningSafetyTimeout(8_000L, "Нет подтверждения микрофона")
          }
        }
      }
      else -> startLocalWatchMic()
    }
  }

  private fun startLocalWatchMic() {
    if (ContextCompat.checkSelfPermission(this, Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
      requestPermissions(arrayOf(Manifest.permission.RECORD_AUDIO), REQ_PERMS)
      replyText = "Нужен доступ к микрофону"
      setCoreState(CoreState.ALERT)
      scheduleReplyDismiss(3_500L)
      return
    }
    if (!audioRecorder.start()) {
      replyText = "Микрофон занят"
      SakuraGestureDispatcher.vibrateError(this)
      setCoreState(CoreState.ALERT)
      scheduleReplyDismiss(3_500L)
      return
    }
    scheduleListeningSafetyTimeout(13_000L, null)
  }

  private fun finishWatchRecordingAndSend() {
    val myTurn = turnSeq
    listeningTimeoutJob?.cancel()
    setCoreState(CoreState.THINKING)
    glView.renderer.setAudioLevel(null)

    lifecycleScope.launch {
      val b64 = audioRecorder.stopAndReadBase64()
      if (turnSeq != myTurn) return@launch
      if (b64.isNullOrBlank()) {
        setCoreState(CoreState.IDLE)
        return@launch
      }
      val telemetry = SakuraLinkClient.latestTelemetry
      val env = SakuraGestureDispatcher.buildUserContextEnvelope(
        telemetry = telemetry,
        triggerType = "pinch_gesture",
        preferredReplyDevice = "watch",
        textOrAudio = b64,
        isAudio = true,
        audioMime = "audio/mp4"
      )
      val reqId = SakuraLinkClient.nextRequestId("env")
      val acked = withContext(Dispatchers.IO) {
        SakuraLinkClient.sendContextEnvelopeWithAck(env, reqId, 3_500L)
      }
      if (turnSeq != myTurn) return@launch
      if (!acked) {
        if (coreState != CoreState.ALERT) showErrorFeedback("Нет связи с телефоном")
      } else {
        Log.i(TAG, "Watch UserContextEnvelope ACKed by A34 (audio ${b64.length} chars, req=$reqId)")
        scheduleListeningSafetyTimeout(20_000L, "VPS не ответил")
      }
    }
  }

  private fun openSettingsMenu() {
    wakeFromSoftAod()
    SakuraGestureDispatcher.vibrateShort(this, 35L)
    if (coreState == CoreState.LISTENING || coreState == CoreState.THINKING || coreState == CoreState.SPEAKING) {
      turnSeq++
      audioRecorder.cancel()
      listeningTimeoutJob?.cancel()
      replyDismissJob?.cancel()
      glView.renderer.setAudioLevel(null)
      replyText = ""
      setCoreState(CoreState.IDLE)
    }
    Log.i(TAG, "Opening PinchSettingsActivity")
    startActivity(Intent(this@SakuraHomeActivity, PinchSettingsActivity::class.java))
  }

  private fun handleBottomButtonPress() {
    val eventNow = SystemClock.elapsedRealtime()
    if (eventNow - lastBackEventMs < 60L) return
    lastBackEventMs = eventNow

    wakeFromSoftAod()
    ensureOrbFocus("back_button")

    if (coreState == CoreState.LISTENING || coreState == CoreState.THINKING || coreState == CoreState.SPEAKING || replyText.isNotBlank()) {
      val wasSpeaking = coreState == CoreState.SPEAKING
      turnSeq++
      audioRecorder.cancel()
      listeningTimeoutJob?.cancel()
      replyDismissJob?.cancel()
      glView.renderer.setAudioLevel(null)
      replyText = ""
      SakuraGestureDispatcher.vibrateShort(this, 25L)
      setCoreState(CoreState.IDLE)
      if (wasSpeaking) {
        lifecycleScope.launch(Dispatchers.IO) {
          SakuraLinkClient.sendTtsStop()
        }
      }
      return
    }

    val now = SystemClock.elapsedRealtime()
    if (now - lastBackDownMs <= 300L) {
      backSingleTapJob?.cancel()
      lastBackDownMs = 0L
      SakuraGestureDispatcher.vibrateShort(this, 40L)
      launchMirPay()
      return
    }

    lastBackDownMs = now
    backSingleTapJob?.cancel()
    backSingleTapJob = lifecycleScope.launch {
      delay(300L)
      cycleMicRouteMode()
    }
  }

  private fun cycleMicRouteMode() {
    micRouteMode = micRouteMode.next()
    getSharedPreferences(SakuraLinkClient.PREFS_NAME, MODE_PRIVATE)
      .edit()
      .putString(SakuraLinkClient.KEY_MIC_ROUTE, micRouteMode.prefValue)
      .apply()
    val pattern = when (micRouteMode) {
      MicRouteMode.AUTO -> longArrayOf(0L, 25L, 45L, 25L)
      MicRouteMode.WATCH -> longArrayOf(0L, 40L)
      MicRouteMode.PC -> longArrayOf(0L, 55L, 55L, 55L)
      MicRouteMode.PHONE -> longArrayOf(0L, 25L, 40L, 25L, 40L, 25L)
    }
    SakuraGestureDispatcher.vibratePattern(this, pattern)
    Log.i(TAG, "Mic route mode cycled -> ${micRouteMode.prefValue}")
    renderState()
  }

  private fun launchMirPay() {
    val packages = listOf("ru.nspk.mirpay.wear", "ru.nspk.mirpay")
    for (pkg in packages) {
      try {
        packageManager.getPackageInfo(pkg, PackageManager.PackageInfoFlags.of(0))
        val launch = packageManager.getLaunchIntentForPackage(pkg) ?: continue
        launch.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        startActivity(launch)
        Log.i(TAG, "Launched Mir Pay ($pkg)")
        return
      } catch (_: Exception) {}
    }
    Log.w(TAG, "Mir Pay not installed on watch")
  }

  private fun setCoreState(next: CoreState) {
    coreState = next
    if (next != CoreState.LISTENING && next != CoreState.THINKING) {
      remoteWakeId = null
      activeMicTarget = null
    }
    if (next != CoreState.IDLE && next != CoreState.WAITING) {
      wakeFromSoftAod()
    } else {
      resetInactivityTimer()
    }
    renderState()
  }

  private fun wakeFromSoftAod() {
    if (isSoftAod) {
      isSoftAod = false
      if (!isSystemAmbient) {
        glView.setActiveRenderMode(true)
      }
      renderState()
    }
    resetInactivityTimer()
  }

  private fun resetInactivityTimer() {
    inactivityJob?.cancel()
    if (isSystemAmbient) return
    if (coreState !in setOf(CoreState.IDLE, CoreState.WAITING) || replyText.isNotBlank()) return

    inactivityJob = lifecycleScope.launch {
      delay(INACTIVITY_AOD_MS)
      if (!isSystemAmbient && coreState in setOf(CoreState.IDLE, CoreState.WAITING) && replyText.isBlank()) {
        Log.i(TAG, "12s idle -> entering soft AoD (RENDERMODE_WHEN_DIRTY)")
        isSoftAod = true
        glView.setActiveRenderMode(false)
        renderState()
      }
    }
  }

  private fun showErrorFeedback(message: String, dismissMs: Long = 4_200L) {
    listeningTimeoutJob?.cancel()
    audioRecorder.cancel()
    glView.renderer.setAudioLevel(null)
    wakeFromSoftAod()
    SakuraGestureDispatcher.vibrateError(this)
    replyText = message
    setCoreState(CoreState.ALERT)
    scheduleReplyDismiss(dismissMs)
  }

  private fun scheduleListeningSafetyTimeout(ms: Long, timeoutErrorMessage: String? = null) {
    listeningTimeoutJob?.cancel()
    listeningTimeoutJob = lifecycleScope.launch {
      delay(ms)
      if (coreState == CoreState.LISTENING || coreState == CoreState.THINKING) {
        if (!timeoutErrorMessage.isNullOrBlank()) {
          showErrorFeedback(timeoutErrorMessage)
        } else {
          audioRecorder.cancel()
          glView.renderer.setAudioLevel(null)
          setCoreState(CoreState.IDLE)
        }
      }
    }
  }

  private fun scheduleReplyDismiss(ms: Long) {
    replyDismissJob?.cancel()
    replyDismissJob = lifecycleScope.launch {
      delay(ms)
      replyText = ""
      setCoreState(CoreState.IDLE)
    }
  }

  private fun renderState() {
    val ambientNow = isSystemAmbient || isSoftAod
    val visible = isForegroundActive && !ambientNow && replyText.isBlank() &&
      !SakuraPinchSensorService.configuring
    SakuraLinkClient.cards.take(SystemClock.elapsedRealtime(), visible, coreState)?.let {
      coreState = CoreState.ALERT
      replyText = it
      scheduleReplyDismiss(10_000L)
    }
    val visualState = if (ambientNow) CoreState.AOD else coreState
    glView.renderer.setCoreState(visualState)
    hudOverlay.render(
      coreState = visualState,
      telemetry = SakuraLinkClient.latestTelemetry,
      micMode = micRouteMode,
      replyText = replyText,
      activeMicTarget = activeMicTarget,
      isAmbient = ambientNow
    )
    if (ambientNow) {
      glView.requestRender()
    }
  }

  // --- SakuraLinkClient.Listener ---

  override fun onTelemetryUpdated(telemetry: ClanTelemetry, remoteState: String?) {
    runOnUiThread {
      if (replyText.isBlank() && coreState !in setOf(CoreState.LISTENING, CoreState.THINKING, CoreState.SPEAKING) && !remoteState.isNullOrBlank()) {
        val mapped = when (remoteState.lowercase(Locale.ROOT)) {
          "listening" -> CoreState.LISTENING
          "thinking" -> CoreState.THINKING
          "speaking" -> CoreState.SPEAKING
          "alert" -> CoreState.ALERT
          else -> if (telemetry.vpsOnline || telemetry.btConnected) CoreState.IDLE else CoreState.WAITING
        }
        if (mapped != coreState) {
          coreState = mapped
          if (mapped != CoreState.IDLE && mapped != CoreState.WAITING) wakeFromSoftAod()
        }
      }
      renderState()
    }
  }

  override fun onReplyReceived(text: String, state: String?) {
    runOnUiThread {
      if (state == "alert") {
        renderState()
        return@runOnUiThread
      }
      listeningTimeoutJob?.cancel()
      wakeFromSoftAod()
      replyText = text
      remoteWakeId = null
      activeMicTarget = null
      coreState = CoreState.SPEAKING
      renderState()
      scheduleReplyDismiss(10_000L)
    }
  }

  override fun onLinkChanged(connected: Boolean) {
    runOnUiThread {
      renderState()
    }
  }

  override fun onAckReceived(reqId: String?, status: String) {
    if (status != "listening" || reqId == null) return
    runOnUiThread {
      if (remoteWakeId != reqId || coreState != CoreState.THINKING) return@runOnUiThread
      setCoreState(CoreState.LISTENING)
      scheduleListeningSafetyTimeout(14_000L, "VPS не ответил")
    }
  }

  override fun onErrorReceived(reqId: String?, message: String) {
    runOnUiThread {
      if (reqId?.startsWith("pinch_") == true && reqId != remoteWakeId) return@runOnUiThread
      showErrorFeedback(message)
    }
  }

  // --- Sensors & Receivers ---

  private fun registerReceiversAndSensors() {
    val initialBat = ContextCompat.registerReceiver(
      this,
      batteryReceiver,
      IntentFilter(Intent.ACTION_BATTERY_CHANGED),
      ContextCompat.RECEIVER_NOT_EXPORTED
    )
    batteryReceiverRegistered = true
    updateWatchBattery(initialBat)

    ContextCompat.registerReceiver(
      this,
      timeTickReceiver,
      IntentFilter(Intent.ACTION_TIME_TICK),
      ContextCompat.RECEIVER_NOT_EXPORTED
    )
    timeTickRegistered = true

    sensorManager = getSystemService(SensorManager::class.java)
    registerHealthSensors()
  }

  private var heartRateRegistered = false

  private fun hasBluetoothConnectPermission(): Boolean {
    return if (android.os.Build.VERSION.SDK_INT >= android.os.Build.VERSION_CODES.S) {
      ContextCompat.checkSelfPermission(this, Manifest.permission.BLUETOOTH_CONNECT) == PackageManager.PERMISSION_GRANTED
    } else {
      true
    }
  }

  private fun startLinkServiceIfPermitted() {
    if (hasBluetoothConnectPermission()) {
      SakuraLinkService.start(applicationContext)
    }
  }

  private fun hasHeartRatePermission(): Boolean {
    return if (android.os.Build.VERSION.SDK_INT >= 36) {
      ContextCompat.checkSelfPermission(this, "android.permission.health.READ_HEART_RATE") == PackageManager.PERMISSION_GRANTED
    } else {
      ContextCompat.checkSelfPermission(this, Manifest.permission.BODY_SENSORS) == PackageManager.PERMISSION_GRANTED
    }
  }

  private fun registerHeartRateSensor() {
    if (heartRateRegistered) return
    val mgr = sensorManager ?: return
    if (hasHeartRatePermission()) {
      mgr.getDefaultSensor(Sensor.TYPE_HEART_RATE)?.let {
        if (mgr.registerListener(this, it, SensorManager.SENSOR_DELAY_NORMAL)) {
          heartRateRegistered = true
        }
      }
    }
  }

  private fun unregisterHeartRateSensor() {
    if (!heartRateRegistered) return
    val mgr = sensorManager ?: return
    mgr.getDefaultSensor(Sensor.TYPE_HEART_RATE)?.let {
      mgr.unregisterListener(this, it)
    }
    heartRateRegistered = false
  }

  private fun registerHealthSensors() {
    val mgr = sensorManager ?: return
    if (isForegroundActive && !isSystemAmbient) {
      registerHeartRateSensor()
    }
    if (ContextCompat.checkSelfPermission(this, Manifest.permission.ACTIVITY_RECOGNITION) == PackageManager.PERMISSION_GRANTED) {
      mgr.getDefaultSensor(Sensor.TYPE_STEP_COUNTER)?.let {
        mgr.registerListener(this, it, SensorManager.SENSOR_DELAY_NORMAL)
      }
      mgr.getDefaultSensor(Sensor.TYPE_STEP_DETECTOR)?.let {
        mgr.registerListener(this, it, SensorManager.SENSOR_DELAY_NORMAL)
      }
    }
  }

  override fun onSensorChanged(event: SensorEvent) {
    when (event.sensor.type) {
      Sensor.TYPE_HEART_RATE -> {
        val hr = event.values.firstOrNull()?.toInt() ?: return
        if (hr > 0 && hr != SakuraLinkClient.latestTelemetry.heartRate) {
          SakuraLinkClient.updateLocalSensors(heartRate = hr)
          renderState()
        }
      }
      Sensor.TYPE_STEP_COUNTER -> {
        val rawSteps = event.values.firstOrNull()?.toInt() ?: return
        if (rawSteps < 0) return
        val today = dayKeyFormat.format(Date())
        if (today != stepsDayKey || stepsDayBaseline < 0 || rawSteps < stepsDayBaseline) {
          stepsDayKey = today
          stepsDayBaseline = rawSteps
          getSharedPreferences(SakuraLinkClient.PREFS_NAME, MODE_PRIVATE).edit()
            .putString(SakuraLinkClient.KEY_STEPS_DAY, today)
            .putInt(SakuraLinkClient.KEY_STEPS_BASELINE, rawSteps)
            .apply()
        }
        val stepsToday = (rawSteps - stepsDayBaseline).coerceAtLeast(0)
        if (stepsToday != SakuraLinkClient.latestTelemetry.stepsToday) {
          SakuraLinkClient.updateLocalSensors(stepsToday = stepsToday)
          renderState()
        }
      }
      Sensor.TYPE_STEP_DETECTOR -> {
        SakuraLinkClient.updateLocalSensors(lastStepDetectedAtMs = SystemClock.elapsedRealtime())
      }
    }
  }

  override fun onAccuracyChanged(sensor: Sensor?, accuracy: Int) = Unit

  private fun updateWatchBattery(batteryIntent: Intent? = null) {
    val manager = getSystemService(BatteryManager::class.java)
    val prop = manager?.getIntProperty(BatteryManager.BATTERY_PROPERTY_CAPACITY) ?: -1
    val intentPct = batteryIntent?.let {
      val lvl = it.getIntExtra(BatteryManager.EXTRA_LEVEL, -1)
      val scl = it.getIntExtra(BatteryManager.EXTRA_SCALE, -1)
      if (lvl >= 0 && scl > 0) (lvl * 100) / scl else -1
    } ?: -1
    val pct = prop.takeIf { it in 0..100 } ?: intentPct.takeIf { it in 0..100 }
    if (pct != null && pct != SakuraLinkClient.latestTelemetry.watchBattery) {
      SakuraLinkClient.updateLocalSensors(watchBattery = pct)
    }
  }

  private fun requestMissingPermissions() {
    val needed = mutableListOf(
      Manifest.permission.RECORD_AUDIO,
      Manifest.permission.ACTIVITY_RECOGNITION
    )
    if (android.os.Build.VERSION.SDK_INT >= 36) {
      needed.add("android.permission.health.READ_HEART_RATE")
    } else {
      needed.add(Manifest.permission.BODY_SENSORS)
    }
    if (android.os.Build.VERSION.SDK_INT >= android.os.Build.VERSION_CODES.S) {
      needed.add(Manifest.permission.BLUETOOTH_CONNECT)
      needed.add(Manifest.permission.BLUETOOTH_SCAN)
    }
    if (android.os.Build.VERSION.SDK_INT >= 33) needed.add(Manifest.permission.POST_NOTIFICATIONS)
    val missing = needed.filter {
      ContextCompat.checkSelfPermission(this, it) != PackageManager.PERMISSION_GRANTED
    }
    if (missing.isNotEmpty()) {
      requestPermissions(missing.toTypedArray(), REQ_PERMS)
    }
  }

  override fun onRequestPermissionsResult(
    requestCode: Int,
    permissions: Array<String>,
    grantResults: IntArray
  ) {
    super.onRequestPermissionsResult(requestCode, permissions, grantResults)
    if (requestCode == REQ_PERMS) {
      registerHealthSensors()
      startLinkServiceIfPermitted()
      SakuraLinkClient.triggerReconnect()
    }
  }

  override fun onResume() {
    super.onResume()
    isForegroundActive = true
    micRouteMode = MicRouteMode.fromPref(
      getSharedPreferences(SakuraLinkClient.PREFS_NAME, MODE_PRIVATE)
        .getString(SakuraLinkClient.KEY_MIC_ROUTE, MicRouteMode.AUTO.prefValue)
    )
    if (!pinchReceiverRegistered) {
      ContextCompat.registerReceiver(
        this,
        pinchReceiver,
        IntentFilter(SakuraLinkClient.ACTION_DOUBLE_PINCH),
        ContextCompat.RECEIVER_NOT_EXPORTED
      )
      pinchReceiverRegistered = true
    }
    if (!SakuraPinchSensorService.configuring) SakuraPinchSensorService.sync(applicationContext)
    if (!isSystemAmbient) registerHeartRateSensor()
    glView.onResume()
    glView.renderer.resetFrameClock()
    if (!isSystemAmbient) {
      isSoftAod = false
      glView.setActiveRenderMode(true)
      resetInactivityTimer()
    } else {
      glView.setActiveRenderMode(false)
    }
    updateWatchBattery()
    SakuraLinkClient.triggerReconnect()
    lifecycleScope.launch(Dispatchers.IO) {
      SakuraLinkClient.sendSyncRequest()
      SakuraLinkClient.sendHealthPing()
    }
    ensureOrbFocus("onResume")
    renderState()
  }

  override fun onPause() {
    isForegroundActive = false
    if (pinchReceiverRegistered) {
      try {
        unregisterReceiver(pinchReceiver)
      } catch (_: IllegalArgumentException) {}
      pinchReceiverRegistered = false
    }
    inactivityJob?.cancel()
    unregisterHeartRateSensor()
    if (!isSystemAmbient) {
      glView.onPause()
    }
    super.onPause()
  }

  override fun onDestroy() {
    isForegroundActive = false
    inactivityJob?.cancel()
    replyDismissJob?.cancel()
    listeningTimeoutJob?.cancel()
    backSingleTapJob?.cancel()
    audioRecorder.cancel()
    SakuraLinkClient.removeListener(this)
    sensorManager?.unregisterListener(this)
    if (batteryReceiverRegistered) unregisterReceiver(batteryReceiver)
    if (timeTickRegistered) unregisterReceiver(timeTickReceiver)
    if (pinchReceiverRegistered) unregisterReceiver(pinchReceiver)
    super.onDestroy()
  }

  private fun maybeStartLocalMicFromIntent(src: Intent?) {
    if (src?.getBooleanExtra(EXTRA_START_LOCAL_MIC, false) != true) return
    src.removeExtra(EXTRA_START_LOCAL_MIC)
    if (coreState == CoreState.LISTENING || coreState == CoreState.THINKING) return
    wakeFromSoftAod()
    activeMicTarget = "watch"
    replyText = ""
    listeningTimeoutJob?.cancel()
    replyDismissJob?.cancel()
    SakuraGestureDispatcher.vibrateShort(this, 35L)
    setCoreState(CoreState.LISTENING)
    startLocalWatchMic()
  }

  companion object {
    private const val TAG = "SakuraOS"
    private const val REQ_PERMS = 2001
    private const val INACTIVITY_AOD_MS = 12_000L
    const val EXTRA_START_LOCAL_MIC = "ru.sakura.mobile.wear.START_LOCAL_MIC"

    @Volatile
    var isForegroundActive: Boolean = false
      private set
  }
}
