package expo.modules.sakurawake

import android.Manifest
import android.annotation.SuppressLint
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.content.res.AssetManager
import android.media.AudioFormat
import android.media.AudioRecord
import android.media.MediaRecorder
import android.net.Uri
import android.nfc.NfcAdapter
import android.nfc.Tag
import android.nfc.tech.IsoDep
import android.os.Build
import android.os.Bundle
import android.os.PowerManager
import android.os.SystemClock
import android.provider.Settings
import android.util.Log
import android.view.WindowManager
import androidx.core.content.ContextCompat
import expo.modules.kotlin.exception.Exceptions
import expo.modules.kotlin.modules.Module
import expo.modules.kotlin.modules.ModuleDefinition
import org.json.JSONArray
import org.json.JSONObject
import org.vosk.LibVosk
import org.vosk.LogLevel
import org.vosk.Model
import org.vosk.Recognizer
import java.io.File
import java.io.FileOutputStream
import java.util.concurrent.atomic.AtomicBoolean

private const val EVENT_WAKE = "onWakeWord"
private const val EVENT_STATE = "onWakeState"
private const val EVENT_MEDIA = "onMediaAction"
private const val EVENT_TTS_STATE = "onTtsState"
private const val EVENT_TTS_LEVEL = "onTtsAudioLevel"
private const val EVENT_NATIVE_VPS_MSG = "onNativeVpsMessage"
private const val EVENT_NATIVE_CONN_STATE = "onNativeConnectionState"
private const val EVENT_NATIVE_SERVER_KEY = "onNativeServerKeyRotated"
private const val EVENT_NATIVE_DEVICE_ID = "onNativeDeviceIdAssigned"
private const val MODEL_ASSET_DIR = "vosk-model-small-ru-0.22"
private const val SAMPLE_RATE = 16000

class SakuraWakeModule : Module() {
  private val ctx: Context
    get() = appContext.reactContext ?: throw Exceptions.ReactContextLost()

  private var model: Model? = null
  private val running = AtomicBoolean(false)
  private var workerThread: Thread? = null
  private val lock = Any()
  private var nfcReaderEnabled = false

  private val sakuraAidSelect = byteArrayOf(
    0x00, 0xA4.toByte(), 0x04, 0x00, 0x08,
    0xF0.toByte(), 0x53, 0x41, 0x4B, 0x55, 0x52, 0x41, 0x01, 0x00
  )

  override fun definition() = ModuleDefinition {
    Name("SakuraWake")

    Events(
      EVENT_WAKE,
      EVENT_STATE,
      EVENT_MEDIA,
      EVENT_TTS_STATE,
      EVENT_TTS_LEVEL,
      EVENT_NATIVE_VPS_MSG,
      EVENT_NATIVE_CONN_STATE,
      EVENT_NATIVE_SERVER_KEY,
      EVENT_NATIVE_DEVICE_ID,
      "onWatchRequest",
      "onWatchTelemetry",
      "onNfcTap"
    )

    OnCreate {
      PhoneQuick.foreground = { appContext.currentActivity }
      PhoneQuick.wakeListening = { running.get() }
      SakuraNotifications.ensureChannels(ctx)
      SakuraWatchBridge.requestListener = { json ->
        try {
          sendEvent("onWatchRequest", mapOf("json" to json))
        } catch (error: Exception) {
          Log.e("SakuraWatch", "Failed to emit watch request to JavaScript", error)
        }
      }
      SakuraWatchBridge.telemetryListener = { json ->
        try {
          sendEvent("onWatchTelemetry", mapOf("json" to json))
        } catch (error: Exception) {
          Log.e("SakuraWatch", "Failed to emit watch health to JavaScript", error)
        }
      }
      SakuraMediaBus.actionListener = { action, posMs ->
        try {
          sendEvent(EVENT_MEDIA, mapOf("action" to action, "positionMs" to posMs))
        } catch (_: Exception) {}
      }
      SakuraTtsPlayer.onSpeakingChange = { speaking ->
        try {
          sendEvent(EVENT_TTS_STATE, mapOf("speaking" to speaking))
        } catch (_: Exception) {}
      }
      SakuraTtsPlayer.onAudioLevel = { level ->
        try {
          sendEvent(EVENT_TTS_LEVEL, mapOf("level" to level.toDouble()))
        } catch (_: Exception) {}
      }
      SakuraNativeTransport.onMessageForJs = { json ->
        try {
          sendEvent(EVENT_NATIVE_VPS_MSG, mapOf("json" to json))
        } catch (_: Exception) {}
      }
      SakuraNativeTransport.onConnectionStateForJs = { snap ->
        try {
          sendEvent(EVENT_NATIVE_CONN_STATE, snap)
        } catch (_: Exception) {}
      }
      SakuraNativeTransport.onServerKeyRotatedForJs = { newPub ->
        try {
          sendEvent(EVENT_NATIVE_SERVER_KEY, mapOf("pub" to newPub))
        } catch (_: Exception) {}
      }
      SakuraNativeTransport.onDeviceIdAssignedForJs = { deviceId ->
        try {
          sendEvent(EVENT_NATIVE_DEVICE_ID, mapOf("deviceId" to deviceId))
        } catch (_: Exception) {}
      }
    }

    Function("configureTrustedCalls") {
      PhoneTrusted.configure(appContext.currentActivity)
    }

    Function("configurePhoneSteps") {
      PhoneSteps.configure(appContext.currentActivity)
    }

    Function("configurePhoneFolder") {
      PhoneFolderActivity.open(appContext.currentActivity)
    }

    Function("configurePhoneActions") {
      val activity = appContext.currentActivity ?: return@Function false
      PhoneQuick.configure(activity)
      true
    }

    Function("isSupported") {
      try {
        val list = ctx.assets.list(MODEL_ASSET_DIR)
        list != null && list.isNotEmpty()
      } catch (_: Exception) {
        false
      }
    }

    AsyncFunction("start") { phrases: List<String>? ->
      val phraseList = if (phrases.isNullOrEmpty()) {
        listOf("сакура", "привет сакура", "слушай сакура", "эй сакура")
      } else {
        phrases.map { it.trim().lowercase() }.filter { it.isNotEmpty() }
      }
      startListening(phraseList)
    }

    AsyncFunction("stop") {
      stopListening()
      true
    }

    AsyncFunction("sendWatchTelemetry") { json: String ->
      SakuraWatchBridge.sendJsTelemetry(ctx, json)
    }

    AsyncFunction("sendWatchReply") { text: String ->
      SakuraWatchBridge.sendReply(text)
    }

    AsyncFunction("sendWatchAlert") { text: String ->
      SakuraWatchBridge.sendReply(text, "alert")
    }

    AsyncFunction("sendWatchListening") { reqId: String ->
      SakuraLinkServer.sendAck(reqId, "listening")
    }

    AsyncFunction("sendWatchError") { reqId: String?, message: String ->
      SakuraWatchBridge.sendError(reqId, message)
    }

    Function("ackWatchRequest") { reqId: String ->
      SakuraWatchBridge.ackFromJs(reqId)
    }

    Function("syncTransportConfig") { config: Map<String, Any?> ->
      SakuraNativeTransport.syncConfig(ctx, config)
      true
    }

    Function("setJsForegroundActive") { active: Boolean ->
      SakuraWatchBridge.jsForegroundActive = active
      SakuraNativeTransport.setJsForegroundActive(ctx, active)
      true
    }

    Function("isNativeTransportSupported") {
      true
    }

    Function("nativeSendJson") { json: String ->
      SakuraNativeTransport.sendJsonFromJs(json)
    }

    Function("getNativeConnectionState") {
      SakuraNativeTransport.getConnectionStateSnapshot()
    }

    Function("nativeReconnect") {
      SakuraNativeTransport.reconnectNow(ctx, "js_manual")
    }

    Function("nativeDisconnect") {
      SakuraNativeTransport.disconnectManually()
      true
    }

    Function("isIgnoringBatteryOptimizations") {
      if (Build.VERSION.SDK_INT < Build.VERSION_CODES.M) {
        true
      } else {
        val pm = ctx.getSystemService(PowerManager::class.java)
        pm?.isIgnoringBatteryOptimizations(ctx.packageName) ?: false
      }
    }

    @SuppressLint("BatteryLife")
    Function("requestIgnoreBatteryOptimizations") {
      if (Build.VERSION.SDK_INT < Build.VERSION_CODES.M) return@Function true
      val pm = ctx.getSystemService(PowerManager::class.java)
      if (pm?.isIgnoringBatteryOptimizations(ctx.packageName) == true) return@Function true
      val host = appContext.currentActivity ?: ctx
      val intent = Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS).apply {
        data = Uri.parse("package:${ctx.packageName}")
        if (host !is android.app.Activity) {
          addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        }
      }
      try {
        host.startActivity(intent)
        true
      } catch (_: Exception) {
        try {
          val fallback = Intent(Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS).apply {
            if (host !is android.app.Activity) {
              addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
            }
          }
          host.startActivity(fallback)
          true
        } catch (_: Exception) {
          false
        }
      }
    }

    Function("isBackgroundServiceRunning") {
      SakuraClanService.isServiceRunning
    }

    Function("setKeepScreenAwake") { keepAwake: Boolean ->
      val activity = appContext.currentActivity ?: return@Function false
      activity.runOnUiThread {
        try {
          if (keepAwake) {
            activity.window?.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
          } else {
            activity.window?.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
          }
        } catch (_: Exception) {}
      }
      true
    }

    Function("ttsFeedChunk") { audioBase64: String, sampleRate: Int, turnId: String?, speed: Double ->
      SakuraTtsPlayer.feedChunk(ctx, audioBase64, sampleRate, turnId, speed.toFloat())
    }

    Function("ttsFinishTurn") { turnId: String? ->
      SakuraTtsPlayer.finishTurn(turnId)
      true
    }

    Function("ttsStop") {
      SakuraTtsPlayer.stop()
      true
    }

    Function("isWatchBluetoothConnected") {
      SakuraLinkServer.isWatchConnected
    }

    Function("isHeadphonesConnected") {
      SakuraLinkServer.isHeadphonesConnected(ctx)
    }

    Function("startBackgroundService") {
      SakuraClanService.start(ctx)
      true
    }

    Function("stopBackgroundService") {
      SakuraClanService.stop(ctx)
      true
    }

    Function("enableNfcReader") {
      val activity = appContext.currentActivity ?: return@Function false
      val adapter = NfcAdapter.getDefaultAdapter(ctx) ?: return@Function false
      if (!adapter.isEnabled) return@Function false
      try {
        adapter.enableReaderMode(
          activity,
          { tag -> handleNfcTag(tag) },
          NfcAdapter.FLAG_READER_NFC_A or NfcAdapter.FLAG_READER_SKIP_NDEF_CHECK,
          Bundle()
        )
        nfcReaderEnabled = true
        true
      } catch (e: Exception) {
        Log.w("SakuraNFC", "Failed to enable NFC reader mode", e)
        false
      }
    }

    Function("disableNfcReader") {
      val activity = appContext.currentActivity ?: return@Function false
      val adapter = NfcAdapter.getDefaultAdapter(ctx) ?: return@Function false
      try {
        adapter.disableReaderMode(activity)
      } catch (_: Exception) {}
      nfcReaderEnabled = false
      true
    }

    Function("showNotification") { title: String, body: String, route: String?, tag: String? ->
      SakuraNotifications.showPopup(ctx, title, body, route, tag)
    }

    Function("updateMediaState") { data: Map<String, Any?> ->
      val trackId = (data["trackId"] as? String).orEmpty()
      val title = (data["title"] as? String).orEmpty()
      val artist = (data["artist"] as? String).orEmpty()
      val album = (data["album"] as? String).orEmpty()
      val artworkUrl = data["artworkUrl"] as? String
      val durationMs = (data["durationMs"] as? Number)?.toLong()?.coerceAtLeast(0L) ?: 0L
      val positionMs = (data["positionMs"] as? Number)?.toLong()?.coerceAtLeast(0L) ?: 0L
      val isPlaying = data["isPlaying"] as? Boolean ?: false
      val isLiked = data["isLiked"] as? Boolean ?: false
      val hasPrev = data["hasPrev"] as? Boolean ?: false
      val hasNext = data["hasNext"] as? Boolean ?: false
      SakuraMediaBus.update(
        ctx,
        SakuraMediaPayload(
          trackId = trackId,
          title = title,
          artist = artist,
          album = album,
          artworkUrl = artworkUrl,
          durationMs = durationMs,
          positionMs = positionMs,
          updatedAtElapsedMs = SystemClock.elapsedRealtime(),
          isPlaying = isPlaying,
          isLiked = isLiked,
          hasPrev = hasPrev,
          hasNext = hasNext,
        )
      )
      true
    }

    Function("clearMediaState") {
      SakuraMediaBus.clear(ctx)
      true
    }

    OnDestroy {
      PhoneQuick.foreground = null
      PhoneQuick.wakeListening = null
      if (nfcReaderEnabled) {
        try {
          val activity = appContext.currentActivity
          val adapter = NfcAdapter.getDefaultAdapter(ctx)
          if (activity != null && adapter != null) adapter.disableReaderMode(activity)
        } catch (_: Exception) {}
        nfcReaderEnabled = false
      }
      SakuraWatchBridge.jsForegroundActive = false
      SakuraWatchBridge.requestListener = null
      SakuraWatchBridge.telemetryListener = null
      SakuraMediaBus.actionListener = null
      SakuraTtsPlayer.onSpeakingChange = null
      SakuraTtsPlayer.onAudioLevel = null
      SakuraNativeTransport.onMessageForJs = null
      SakuraNativeTransport.onConnectionStateForJs = null
      SakuraNativeTransport.onServerKeyRotatedForJs = null
      SakuraNativeTransport.onDeviceIdAssignedForJs = null
      try {
        SakuraNativeTransport.setJsForegroundActive(ctx, false)
      } catch (_: Exception) {}
      stopListening()
      synchronized(lock) {
        try {
          model?.close()
        } catch (_: Exception) {}
        model = null
      }
    }
  }

  private fun handleNfcTag(tag: Tag) {
    val iso = IsoDep.get(tag) ?: return
    try {
      iso.connect()
      iso.timeout = 1500
      val resp = iso.transceive(sakuraAidSelect)
      if (resp.size >= 2 &&
        resp[resp.size - 2] == 0x90.toByte() &&
        resp[resp.size - 1] == 0x00.toByte()
      ) {
        val payload = String(resp, 0, resp.size - 2, Charsets.UTF_8)
        Log.i("SakuraNFC", "Read Sakura Watch HCE payload: $payload")
        sendEvent("onNfcTap", mapOf("aid" to "F053414B55524101", "payload" to payload))
      }
    } catch (e: Exception) {
      Log.w("SakuraNFC", "NFC IsoDep read error", e)
    } finally {
      try {
        iso.close()
      } catch (_: Exception) {}
    }
  }

  private fun ensureModelUnpacked(context: Context): File? {
    val targetDir = File(context.filesDir, MODEL_ASSET_DIR)
    val marker = File(targetDir, ".ready_v1")
    if (marker.exists() && File(targetDir, "conf").exists()) {
      return targetDir
    }
    val assets = context.assets
    val rootEntries = assets.list(MODEL_ASSET_DIR)
    if (rootEntries.isNullOrEmpty()) {
      return null
    }
    if (targetDir.exists()) {
      targetDir.deleteRecursively()
    }
    copyAssetTree(assets, MODEL_ASSET_DIR, targetDir)
    marker.writeText("ok")
    return targetDir
  }

  private fun copyAssetTree(assets: AssetManager, assetPath: String, outDir: File) {
    val items = assets.list(assetPath) ?: return
    if (items.isEmpty()) {
      outDir.parentFile?.mkdirs()
      assets.open(assetPath).use { input ->
        FileOutputStream(outDir).use { output ->
          input.copyTo(output)
        }
      }
      return
    }
    outDir.mkdirs()
    for (child in items) {
      copyAssetTree(assets, "$assetPath/$child", File(outDir, child))
    }
  }

  private fun startListening(phrases: List<String>): Boolean {
    val context = ctx
    if (ContextCompat.checkSelfPermission(context, Manifest.permission.RECORD_AUDIO)
      != PackageManager.PERMISSION_GRANTED
    ) {
      emitState("permission_denied")
      return false
    }

    if (running.get()) {
      return true
    }

    val modelDir = ensureModelUnpacked(context)
    if (modelDir == null) {
      emitState("model_missing")
      return false
    }

    LibVosk.setLogLevel(LogLevel.WARNINGS)
    val loadedModel = synchronized(lock) {
      model ?: Model(modelDir.absolutePath).also { model = it }
    }

    val grammarArr = JSONArray()
    phrases.forEach { grammarArr.put(it) }
    grammarArr.put("[unk]")
    val grammar = grammarArr.toString()

    val minBuf = AudioRecord.getMinBufferSize(
      SAMPLE_RATE,
      AudioFormat.CHANNEL_IN_MONO,
      AudioFormat.ENCODING_PCM_16BIT
    )
    if (minBuf <= 0) {
      emitState("mic_error")
      return false
    }

    val bufferShorts = maxOf(minBuf / 2, 1600)
    val record = createAudioRecord(bufferShorts * 2) ?: run {
      emitState("mic_error")
      return false
    }

    running.set(true)
    emitState("listening")

    val thread = Thread {
      var recognizer: Recognizer? = null
      try {
        recognizer = Recognizer(loadedModel, SAMPLE_RATE.toFloat(), grammar)
        record.startRecording()
        val buf = ShortArray(bufferShorts)

        while (running.get()) {
          val n = record.read(buf, 0, buf.size)
          if (n <= 0) continue

          val isFinal = recognizer.acceptWaveForm(buf, n)
          val text = if (isFinal) {
            extractField(recognizer.result, "text")
          } else {
            extractField(recognizer.partialResult, "partial")
          }

          val matched = matchPhrase(text, phrases)
          if (matched != null) {
            running.set(false)
            try {
              record.stop()
            } catch (_: Exception) {}
            try {
              record.release()
            } catch (_: Exception) {}
            emitState("triggered")
            sendEvent(EVENT_WAKE, mapOf("phrase" to matched, "text" to text))
            return@Thread
          }
        }
      } catch (_: Exception) {
        emitState("error")
      } finally {
        running.set(false)
        try {
          if (record.recordingState == AudioRecord.RECORDSTATE_RECORDING) {
            record.stop()
          }
        } catch (_: Exception) {}
        try {
          record.release()
        } catch (_: Exception) {}
        try {
          recognizer?.close()
        } catch (_: Exception) {}
      }
    }
    thread.isDaemon = true
    thread.name = "SakuraWakeWorker"
    workerThread = thread
    thread.start()
    return true
  }

  private fun stopListening() {
    running.set(false)
    val t = workerThread
    workerThread = null
    if (t != null && t.isAlive && Thread.currentThread() !== t) {
      try {
        t.join(500)
      } catch (_: Exception) {}
    }
    emitState("idle")
  }

  private fun createAudioRecord(bufferBytes: Int): AudioRecord? {
    val sources = intArrayOf(
      MediaRecorder.AudioSource.VOICE_RECOGNITION,
      MediaRecorder.AudioSource.MIC
    )
    for (src in sources) {
      try {
        val rec = AudioRecord(
          src,
          SAMPLE_RATE,
          AudioFormat.CHANNEL_IN_MONO,
          AudioFormat.ENCODING_PCM_16BIT,
          bufferBytes
        )
        if (rec.state == AudioRecord.STATE_INITIALIZED) {
          return rec
        }
        rec.release()
      } catch (_: Exception) {}
    }
    return null
  }

  private fun extractField(jsonStr: String?, key: String): String {
    if (jsonStr.isNullOrBlank()) return ""
    return try {
      JSONObject(jsonStr).optString(key, "").trim().lowercase()
    } catch (_: Exception) {
      ""
    }
  }

  private fun matchPhrase(text: String, phrases: List<String>): String? {
    if (text.isEmpty()) return null
    val norm = text.replace('ё', 'е')
    for (p in phrases) {
      val np = p.replace('ё', 'е')
      if (norm.contains(np)) return np
    }
    return null
  }

  private fun emitState(state: String) {
    try {
      sendEvent(EVENT_STATE, mapOf("state" to state))
    } catch (_: Exception) {}
  }
}
