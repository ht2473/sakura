package expo.modules.sakurawake

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import androidx.core.app.NotificationCompat
import androidx.core.app.NotificationManagerCompat
import org.json.JSONObject

/** Present a single-use request on the paired phone, never launch an app from a service. */
internal object PhoneActions {
  private const val CHANNEL = "sakura_phone_actions"
  private val inbox = PhoneInbox()
  fun clear() = inbox.clear()
  fun take(id: String) = inbox.take(id)

  fun receive(context: Context, msg: JSONObject, gen: Int, device: String, enabled: Boolean): JSONObject {
    val req = PhoneRequest.parse(msg, gen, SystemClock.elapsedRealtime())
    val result = JSONObject().put("type", "command_result").put("device_id", device)
      .put("id", msg.optString("id").take(124)).put("action", msg.optString("action"))
    fun answer(ok: Boolean, detail: String) = result.put("ok", ok)
      .put("status", if (ok) "done" else "failed").put("detail", detail)
    if (req == null) return answer(false, "Проверьте параметры команды для телефона.")
    if (!enabled) return answer(false, "Включите уведомления в Сакуре на телефоне.")
    if (!inbox.offer(req)) return answer(false, "Повтор запроса или слишком много ожидающих действий.")
    if (!runCatching { notifyOwner(context, req) }.getOrDefault(false)) {
      inbox.take(req.id)
      return answer(false, "Не удалось показать запрос. Проверьте уведомления Сакуры в Android.")
    }
    val id = req.id
    Handler(Looper.getMainLooper()).postDelayed({ inbox.take(id) }, PhoneRequest.TTL_MS)
    return answer(true, when (req.action) {
      "phone.dial" -> "Запрос на телефоне. Откройте уведомление и подтвердите вызов в приложении «Телефон»."
      "phone.alarm" -> "Запрос на телефоне. Откройте уведомление и проверьте будильник в «Часах»."
      "phone.message" -> "Запрос на телефоне. Откройте уведомление и проверьте черновик. SMS ещё не отправлено."
      "phone.photo" -> "Откройте уведомление на телефоне и выберите до 20 фото для проверки даты съёмки."
      else -> "Запрос на телефоне. Откройте уведомление и проверьте адрес на карте."
    })
  }

  private fun notifyOwner(context: Context, req: PhoneRequest): Boolean {
    if (!NotificationManagerCompat.from(context).areNotificationsEnabled()) return false
    val manager = context.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
      manager.createNotificationChannel(NotificationChannel(
        CHANNEL, "Действия на телефоне", NotificationManager.IMPORTANCE_HIGH
      ).apply { lockscreenVisibility = Notification.VISIBILITY_SECRET })
      if (manager.getNotificationChannel(CHANNEL)?.importance == NotificationManager.IMPORTANCE_NONE) return false
    }
    val intent = Intent(context, PhoneActionActivity::class.java).setAction(req.id)
    val open = PendingIntent.getActivity(context, 0, intent,
      PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_ONE_SHOT)
    val title = when (req.action) {
      "phone.dial" -> "Выбрать номер для звонка"
      "phone.alarm" -> "Настроить будильник"
      "phone.message" -> "Открыть черновик SMS"
      "phone.photo" -> "Сверить дату съёмки"
      else -> "Показать адрес на карте"
    }
    val notification = NotificationCompat.Builder(context, CHANNEL)
      .setSmallIcon(R.drawable.ic_sakura_notif)
      .setContentTitle(title).setContentText("Откройте для подтверждения в течение двух минут")
      .setVisibility(NotificationCompat.VISIBILITY_SECRET).setLocalOnly(true)
      .setAutoCancel(true).setTimeoutAfter(PhoneRequest.TTL_MS).setContentIntent(open).build()
    manager.notify(req.id, 0, notification)
    return true
  }
}
