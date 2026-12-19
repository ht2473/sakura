package ru.sakura.mobile.wear

import android.Manifest
import android.content.Intent
import android.content.pm.PackageManager
import android.os.Bundle
import android.speech.RecognitionListener
import android.speech.RecognizerIntent
import android.speech.SpeechRecognizer
import android.speech.tts.TextToSpeech
import android.util.Log
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.core.content.ContextCompat
import androidx.lifecycle.lifecycleScope
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import java.util.Locale

class MainActivity : ComponentActivity() {

    private var speechRecognizer: SpeechRecognizer? = null
    private var tts: TextToSpeech? = null
    private var isListeningState by mutableStateOf(false)
    private var autoCloseJob: Job? = null
    private var lastSpokenReply: String = ""

    private val micPermissionLauncher = registerForActivityResult(
        ActivityResultContracts.RequestPermission(),
    ) { granted ->
        if (granted) {
            startVoiceListening()
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        @Suppress("DEPRECATION")
        overridePendingTransition(0, 0)

        ClanTelemetryStore.init(applicationContext)
        lifecycleScope.launch {
            ClanTelemetryStore.syncWithPhone(applicationContext)
        }

        tts = TextToSpeech(this) { status ->
            if (status == TextToSpeech.SUCCESS) {
                tts?.language = Locale("ru", "RU")
            }
        }

        val hasMirPay = packageManager.getLaunchIntentForPackage(MIR_PAY_PACKAGE) != null
        val autoListen = intent?.getBooleanExtra("autoListen", true) ?: true

        setContent {
            val telemetry by ClanTelemetryStore.state.collectAsState()
            LaunchedEffectSpeak(telemetry.lastReply, telemetry.updatedAt)
            SakuraCoreScreen(
                telemetry = telemetry,
                isListening = isListeningState,
                hasMirPay = hasMirPay,
                onOrbTap = {
                    if (isListeningState) {
                        stopVoiceListening()
                    } else {
                        ensureMicAndListen()
                    }
                },
                onMirPayTap = {
                    launchMirPay()
                },
                onCloseTap = {
                    finishSeamless()
                },
            )
        }

        if (autoListen) {
            ensureMicAndListen()
        }
        scheduleAutoClose(25_000L)
    }

    @androidx.compose.runtime.Composable
    private fun LaunchedEffectSpeak(reply: String, updatedAt: Long) {
        androidx.compose.runtime.LaunchedEffect(reply, updatedAt) {
            if (reply.isNotBlank() && reply != lastSpokenReply && updatedAt > 0L) {
                lastSpokenReply = reply
                tts?.speak(reply, TextToSpeech.QUEUE_FLUSH, null, "sakura_reply")
                scheduleAutoClose(8_000L)
            }
        }
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        lifecycleScope.launch {
            ClanTelemetryStore.syncWithPhone(applicationContext)
        }
        if (intent.getBooleanExtra("autoListen", true)) {
            ensureMicAndListen()
        }
    }

    private fun ensureMicAndListen() {
        val granted = ContextCompat.checkSelfPermission(
            this,
            Manifest.permission.RECORD_AUDIO,
        ) == PackageManager.PERMISSION_GRANTED
        if (granted) {
            startVoiceListening()
        } else {
            micPermissionLauncher.launch(Manifest.permission.RECORD_AUDIO)
        }
    }

    private fun startVoiceListening() {
        if (!SpeechRecognizer.isRecognitionAvailable(this)) {
            Log.w(TAG, "SpeechRecognizer unavailable on watch")
            return
        }
        stopVoiceListening()
        isListeningState = true
        ClanTelemetryStore.setLocalState("listening")

        val recognizer = SpeechRecognizer.createSpeechRecognizer(this)
        speechRecognizer = recognizer
        recognizer.setRecognitionListener(object : RecognitionListener {
            override fun onReadyForSpeech(params: Bundle?) {}
            override fun onBeginningOfSpeech() {}
            override fun onRmsChanged(rmsdB: Float) {}
            override fun onBufferReceived(buffer: ByteArray?) {}
            override fun onEndOfSpeech() {
                isListeningState = false
                ClanTelemetryStore.setLocalState("thinking")
            }
            override fun onError(error: Int) {
                Log.w(TAG, "SpeechRecognizer error=$error")
                isListeningState = false
                ClanTelemetryStore.setLocalState("idle")
            }
            override fun onResults(results: Bundle?) {
                isListeningState = false
                val matches = results?.getStringArrayList(SpeechRecognizer.RESULTS_RECOGNITION)
                val text = matches?.firstOrNull()?.trim().orEmpty()
                if (text.isNotEmpty()) {
                    ClanTelemetryStore.setLocalState("thinking")
                    lifecycleScope.launch {
                        ClanTelemetryStore.sendVoiceCommand(applicationContext, text)
                    }
                    scheduleAutoClose(15_000L)
                } else {
                    ClanTelemetryStore.setLocalState("idle")
                }
            }
            override fun onPartialResults(partialResults: Bundle?) {}
            override fun onEvent(eventType: Int, params: Bundle?) {}
        })

        val recogIntent = Intent(RecognizerIntent.ACTION_RECOGNIZE_SPEECH).apply {
            putExtra(RecognizerIntent.EXTRA_LANGUAGE_MODEL, RecognizerIntent.LANGUAGE_MODEL_FREE_FORM)
            putExtra(RecognizerIntent.EXTRA_LANGUAGE, "ru-RU")
            putExtra(RecognizerIntent.EXTRA_MAX_RESULTS, 1)
        }
        recognizer.startListening(recogIntent)
        scheduleAutoClose(20_000L)
    }

    private fun stopVoiceListening() {
        isListeningState = false
        try {
            speechRecognizer?.stopListening()
            speechRecognizer?.destroy()
        } catch (_: Throwable) {
        }
        speechRecognizer = null
    }

    private fun launchMirPay() {
        val mirIntent = packageManager.getLaunchIntentForPackage(MIR_PAY_PACKAGE)
        if (mirIntent != null) {
            mirIntent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
            startActivity(mirIntent)
        }
    }

    private fun scheduleAutoClose(delayMs: Long) {
        autoCloseJob?.cancel()
        autoCloseJob = lifecycleScope.launch {
            delay(delayMs)
            if (!isListeningState) {
                finishSeamless()
            }
        }
    }

    private fun finishSeamless() {
        finish()
        @Suppress("DEPRECATION")
        overridePendingTransition(0, 0)
    }

    override fun onDestroy() {
        autoCloseJob?.cancel()
        stopVoiceListening()
        tts?.stop()
        tts?.shutdown()
        super.onDestroy()
    }

    companion object {
        private const val TAG = "SakuraWearMain"
        private const val MIR_PAY_PACKAGE = "ru.nspk.mirpay.wear"
    }
}
