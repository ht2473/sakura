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

/** A request is single-use. The default route is a local notification. */
internal object PhoneActions {
  private const val CHANNEL = "sakura_phone_actions"
  private val inbox = PhoneInbox()
  fun clear() = inbox.clear()
  fun take(id: String) = inbox.take(id)

  fun receive(context: Context, msg: JSONObject, gen: Int, device: String, enabled: Boolean): JSONObject {
    val event = msg.optString("action") == "phone.event"
    val req = if (event && Build.VERSION.SDK_INT < 26) null
      else PhoneRequest.parse(msg, gen, SystemClock.elapsedRealtime())
    val result = JSONObject().put("type", "command_result").put("device_id", device)
      .put("id", msg.optString("id").take(124)).put("action", msg.optString("action"))
    fun answer(ok: Boolean, detail: String, effect: String = if (ok) "pending" else "failed") =
      result.put("ok", ok).put("effect", effect)
        .put("status", if (ok) "done" else "failed").put("detail", detail)
    if (req == null) return answer(false, if (event)
      "Проверьте дату и время события с учётом часового пояса телефона. Нужен Android 8 или новее."
      else "Проверьте параметры команды для телефона.")
    if (req.action == "phone.check") {
      if (!SakuraNativeTransport.phoneCheckAllowed(req) || !inbox.offer(req) || inbox.take(req.id) != req)
        return answer(false, "Проверка телефона недоступна.")
      val folder = runCatching {
        PhoneFolder.selection(context)?.let { PhoneFolder.available(context, it) } == true
      }.getOrDefault(false)
      val notifications = enabled && runCatching { notificationsAllowed(context, create = false) }.getOrDefault(false)
      val calls = runCatching { PhoneTrusted.configured(context) }.getOrDefault(false)
      if (!SakuraNativeTransport.phoneCheckAllowed(req)) return answer(false, "Изменилось подключение телефона.")
      result.put("diagnostics", diagnostics(folder, notifications, calls))
      return answer(true, "Настройки телефона проверены.", "checked")
    }
    if (!enabled) return answer(false, "Включите уведомления в Сакуре на телефоне.")
    if (!runCatching { notificationsAllowed(context) }.getOrDefault(false))
      return answer(false, "Проверьте уведомления Сакуры в настройках Android.")
    if (!inbox.offer(req)) return answer(false, "Повтор запроса или слишком много ожидающих действий.")
    val quick = runCatching { PhoneQuick.dispatch(context, req) }.getOrDefault(PhoneQuick.failed)
    if (quick != null) {
      inbox.take(req.id)
      quick.percent?.let { result.put("percent", it) }
      return when (quick.effect) {
        "volume_set" -> answer(true, "Громкость проверена на телефоне.", quick.effect)
        "media_dispatched" -> answer(true, "Команда плеера передана Android.", quick.effect)
        "app_dispatched" -> answer(true, "Запуск приложения передан Android.", quick.effect)
        else -> answer(false, "Нет подтверждения действия от Android. Проверьте телефон.")
      }
    }
    if (!SakuraNativeTransport.isPhoneRequestActive(req)) {
      inbox.take(req.id)
      return answer(false, "Изменилось подключение телефона.")
    }
    val prompted = runCatching { PhoneTrusted.prompt(context, req) }.getOrDefault(false)
    if (!prompted && !runCatching { notifyOwner(context, req) }.getOrDefault(false)) {
      inbox.take(req.id)
      return answer(false, "Не удалось показать запрос. Проверьте уведомления Сакуры в Android.")
    }
    val id = req.id
    Handler(Looper.getMainLooper()).postDelayed({ inbox.take(id) }, PhoneRequest.TTL_MS)
    return answer(true, when (req.action) {
      "phone.dial" -> "Запрос на телефоне. Проверьте номер и подтвердите вызов на телефоне."
      "phone.alarm" -> "Запрос на телефоне. Откройте уведомление и проверьте будильник в «Часах»."
      "phone.message" -> "Запрос на телефоне. Откройте уведомление и проверьте черновик. SMS ещё не отправлено."
      "phone.mail" -> "Выберите почтовое приложение на телефоне. Письмо ещё не отправлено."
      "phone.route" -> "Выберите приложение на телефоне и проверьте маршрут."
      "phone.event" -> "Проверьте время в календаре на телефоне. Событие ещё не сохранено."
      "phone.photo" -> "Откройте уведомление на телефоне и выберите до 20 фото для проверки даты съёмки."
      else -> "Запрос на телефоне. Откройте уведомление и проверьте действие."
    })
  }

  internal fun diagnostics(folder: Boolean, notifications: Boolean, calls: Boolean) = JSONObject()
    .put("folder", folder).put("notifications", notifications).put("calls", calls)
    .put("handoff", PhoneRequest.features.containsAll(listOf("phone.note", "phone.share", "phone.search")))

  private fun notificationsAllowed(context: Context, create: Boolean = true): Boolean {
    if (!NotificationManagerCompat.from(context).areNotificationsEnabled()) return false
    val manager = context.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
      if (create) manager.createNotificationChannel(NotificationChannel(
        CHANNEL, "Действия на телефоне", NotificationManager.IMPORTANCE_HIGH
      ).apply { lockscreenVisibility = Notification.VISIBILITY_SECRET })
      if (manager.getNotificationChannel(CHANNEL)?.importance == NotificationManager.IMPORTANCE_NONE) return false
    }
    return true
  }

  private fun notifyOwner(context: Context, req: PhoneRequest): Boolean {
    val manager = context.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
    val intent = Intent(context, PhoneActionActivity::class.java).setAction(req.id)
    val open = PendingIntent.getActivity(context, 0, intent,
      PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_ONE_SHOT)
    val title = PhoneRequest.titles.getValue(req.action)
    val notification = NotificationCompat.Builder(context, CHANNEL)
      .setSmallIcon(R.drawable.ic_sakura_notif)
      .setContentTitle(title).setContentText("Откройте для подтверждения в течение двух минут")
      .setVisibility(NotificationCompat.VISIBILITY_SECRET).setLocalOnly(true)
      .setAutoCancel(true).setTimeoutAfter(PhoneRequest.TTL_MS).setContentIntent(open).build()
    manager.notify(req.id, 0, notification)
    return true
  }
}
