package expo.modules.sakurawake

import android.annotation.TargetApi
import android.app.Activity
import android.content.Intent
import android.speech.RecognitionSupport
import android.speech.RecognitionSupportCallback
import android.speech.RecognizerIntent
import android.speech.SpeechRecognizer

/** Both selection and confirmation require an installed offline Russian recognizer. */
@TargetApi(33)
internal object CallInput {
  fun prepare(activity: Activity, recognizer: SpeechRecognizer, result: (Intent?) -> Unit) {
    val intent = Intent(RecognizerIntent.ACTION_RECOGNIZE_SPEECH)
      .putExtra(RecognizerIntent.EXTRA_LANGUAGE_MODEL, RecognizerIntent.LANGUAGE_MODEL_FREE_FORM)
      .putExtra(RecognizerIntent.EXTRA_LANGUAGE, "ru-RU")
      .putExtra(RecognizerIntent.EXTRA_PREFER_OFFLINE, true)
      .putExtra(RecognizerIntent.EXTRA_PARTIAL_RESULTS, false)
      .putExtra(RecognizerIntent.EXTRA_MAX_RESULTS, 1)
    recognizer.checkRecognitionSupport(intent, activity.mainExecutor, object : RecognitionSupportCallback {
      override fun onSupportResult(support: RecognitionSupport) {
        val available = support.installedOnDeviceLanguages.any {
          it.equals("ru-RU", true) || it.equals("ru", true)
        }
        result(if (available) intent else null)
      }
      override fun onError(error: Int) = result(null)
    })
  }
}
