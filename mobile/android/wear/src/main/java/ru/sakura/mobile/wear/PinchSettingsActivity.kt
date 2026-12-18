package ru.sakura.mobile.wear

import android.app.Activity
import android.content.Context
import android.content.Intent
import android.graphics.Color
import android.graphics.drawable.GradientDrawable
import android.hardware.Sensor
import android.hardware.SensorEvent
import android.hardware.SensorEventListener
import android.hardware.SensorManager
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.view.Gravity
import android.view.ViewGroup
import android.view.WindowManager
import android.widget.Button
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView

/** Calibration owns both sensors exclusively. Samples are discarded when leaving this screen. */
class PinchSettingsActivity : Activity(), SensorEventListener {
  private val sensors by lazy { getSystemService(SensorManager::class.java) }
  private val prefs by lazy { getSharedPreferences(SakuraLinkClient.PREFS_NAME, Context.MODE_PRIVATE) }
  private val handler = Handler(Looper.getMainLooper())
  private var trial: PinchTrial? = null
  private var generation = 0
  private val report = Runnable {
    val result = trial ?: return@Runnable
    menu(when {
      !result.adequate() -> "Недостаточно данных датчиков. Повторите проверку"
      result.hits > 0 -> "Срабатываний: ${result.hits}. Повторите калибровку или выберите «Только в Сакуре»"
      else -> "За 15 секунд срабатываний не обнаружено"
    })
  }
  private var training: PinchCalibration? = null
  private lateinit var panel: LinearLayout
  private lateinit var instruction: TextView
  private lateinit var counter: TextView
  private val timeout = Runnable { menu("Время вышло. Попробуйте ещё раз") }
  private fun dp(value: Int) = (value * resources.displayMetrics.density).toInt()

  override fun onCreate(savedInstanceState: Bundle?) {
    super.onCreate(savedInstanceState)
    menu()
  }

  override fun onRestart() {
    super.onRestart()
    menu()
  }

  override fun onStart() {
    super.onStart()
    SakuraPinchSensorService.configuring = true
    SakuraPinchSensorService.sync(this)
  }

  override fun onStop() {
    if (training != null || trial != null) menu("Проверка отменена")
    generation++
    SakuraPinchSensorService.configuring = false
    SakuraPinchSensorService.sync(this)
    super.onStop()
  }

  private fun page() {
    generation++
    val inset = (resources.displayMetrics.widthPixels * 0.13f).toInt()
    panel = LinearLayout(this).apply {
      orientation = LinearLayout.VERTICAL
      gravity = Gravity.CENTER
      setPadding(inset, dp(22), inset, dp(26))
    }
    setContentView(ScrollView(this).apply {
      isFillViewport = true
      addView(panel, ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT)
    })
  }

  private fun label(value: String, size: Float, color: Int = Color.WHITE) =
    TextView(this).apply {
      gravity = Gravity.CENTER
      text = value
      textSize = size
      setTextColor(color)
      setPadding(0, dp(3), 0, dp(4))
      panel.addView(this)
    }

  private fun button(title: String, primary: Boolean = false, action: () -> Unit) {
    val b = Button(this).apply {
      isAllCaps = false
      text = title
      textSize = 13f
      setTextColor(if (primary) Color.BLACK else Color.WHITE)
      background = GradientDrawable().apply {
        cornerRadius = dp(26).toFloat()
        setColor(Color.parseColor(if (primary) "#FFB4CC" else "#27242D"))
      }
      setOnClickListener { action() }
    }
    panel.addView(b, LinearLayout.LayoutParams(-1, dp(46)).apply { topMargin = dp(5) })
  }

  private fun menu(note: String = "") {
    sensors?.unregisterListener(this)
    handler.removeCallbacks(timeout)
    handler.removeCallbacks(report)
    trial = null
    training = null
    window.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
    page()
    label("Двойная щепотка", 15f)
    val profile = PinchProfile.decode(prefs.getString(SakuraPinchSensorService.PROFILE, null))
    label(note.ifBlank { if (profile == null) "Базовый профиль" else "Личный профиль" }, 12f)
    if (!SakuraLinkClient.latestTelemetry.watchGestureEnabled) label("Жест выключен на телефоне", 12f)
    button("Калибровка", true) { prepare() }
    button("Проверка движений") { testMovement(profile ?: PinchProfile()) }
    button("Телефон") { phone() }
    button("Приложения") { apps() }
    val local = prefs.getBoolean(SakuraGestureDispatcher.ONLY_IN_APP, false)
    button(if (local) "Только в Сакуре" else "И в других приложениях") {
      prefs.edit().putBoolean(SakuraGestureDispatcher.ONLY_IN_APP, !local).apply()
      menu()
    }
    val mode = SakuraPinchSensorService.getMode(this)
    val modeText = when (mode) {
      PinchWakeMode.SCREEN -> "При активном экране"
      PinchWakeMode.ALWAYS -> "Всегда"
      PinchWakeMode.OFF -> "Выключен"
    }
    button(modeText) {
      SakuraPinchSensorService.setMode(this, mode.next())
      menu()
    }
    if (mode == PinchWakeMode.ALWAYS) label("Постоянный режим быстрее расходует заряд", 12f)
    if (profile != null) button("Сбросить профиль") {
      prefs.edit().remove(SakuraPinchSensorService.PROFILE).apply()
      menu()
    }
    button("Готово") { finish() }
  }

  private fun apps() {
    page()
    label("Приложения", 15f)
    val query = Intent(Intent.ACTION_MAIN).addCategory(Intent.CATEGORY_LAUNCHER)
    @Suppress("DEPRECATION")
    val choices = packageManager.queryIntentActivities(query, 0)
      .filter { it.activityInfo.exported && it.activityInfo.enabled && it.activityInfo.packageName != packageName }
      .distinctBy { it.activityInfo.packageName to it.activityInfo.name }
      .map { it.loadLabel(packageManager).toString() to it.activityInfo }
      .sortedBy { it.first.lowercase() }
    if (choices.isEmpty()) label("Нет доступных приложений", 13f)
    for ((name, app) in choices) {
      button(name) {
        try {
          startActivity(Intent(query).setClassName(app.packageName, app.name)
            .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_RESET_TASK_IF_NEEDED))
        } catch (_: RuntimeException) {
          menu("Не удалось открыть приложение")
        }
      }
    }
    button("Назад") { menu() }
  }

  private fun phone(note: String = "") {
    page()
    label("Агент телефона", 15f)
    label(note.ifBlank { "Звук нативного агента до его перезапуска" }, 12f)
    button("Микрофон телефона") { control("mic") }
    button("Остановить речь") { control("stop") }
    button("Без озвучки") { control("mute") }
    button("Снять приглушение") { control("unmute") }
    button("Назад") { menu() }
  }

  private fun control(action: String) {
    if (!SakuraLinkClient.isConnected) return phone("Нет связи с телефоном")
    val t = SakuraLinkClient.latestTelemetry
    val mic = action == "mic"
    if (mic && t.resolveEffectiveMic(MicRouteMode.PHONE) != "phone") {
      return phone("Откройте Сакуру на телефоне и проверьте микрофон")
    }
    page()
    val current = generation
    label("Жду ответа телефона…", 14f)
    Thread({
      val ok = runCatching {
        if (mic) {
          val env = SakuraGestureDispatcher.buildUserContextEnvelope(t, "pinch_gesture", "phone")
          SakuraLinkClient.sendPinchWakeWithAck("watch_menu", "phone", MicRouteMode.PHONE, env)
        } else SakuraLinkClient.sendPhoneControl(action)
      }.getOrDefault(false)
      runOnUiThread {
        if (current == generation && !isFinishing && !isDestroyed) {
          phone(when {
            !ok -> "Нет подтверждения. Проверьте связь и версию агента"
            mic -> "Запрос доставлен. Проверьте микрофон на телефоне"
            else -> "Телефон подтвердил действие"
          })
        }
      }
    }, "SakuraPhoneControl").start()
  }

  private fun startSensors(): Boolean {
    val mgr = sensors
    val acc = mgr?.getDefaultSensor(Sensor.TYPE_LINEAR_ACCELERATION)
    val gyro = mgr?.getDefaultSensor(Sensor.TYPE_GYROSCOPE)
    if (mgr == null || acc == null || gyro == null ||
        !mgr.registerListener(this, gyro, 10_000) || !mgr.registerListener(this, acc, 10_000)) {
      menu("Датчики недоступны")
      return false
    }
    window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
    return true
  }

  private fun testMovement(profile: PinchProfile) {
    if (!startSensors()) return
    page()
    trial = PinchTrial(profile)
    label("15 секунд двигайте рукой как обычно, без щепотки. Микрофон не включится.", 13f)
    counter = label("0", 22f)
    button("Отмена") { menu() }
    handler.postDelayed(report, 15_000L)
  }

  private fun prepare() {
    page()
    label("Как выполнить жест", 15f)
    label("Дважды соедините большой и указательный пальцы. Между парами делайте паузу 2 секунды. Следите за счётчиком.", 13f)
    button("Начать", true) {
      if (!startSensors()) return@button
      training = PinchCalibration()
      page()
      instruction = label("Держите руку спокойно", 15f)
      counter = label("2 сек", 22f, Color.parseColor("#FFB4CC"))
      button("Отмена") { menu() }
      handler.postDelayed(timeout, 45_000)
    }
    button("Назад") { menu() }
  }

  override fun onSensorChanged(event: SensorEvent) {
    val t = event.timestamp / 1_000_000L
    if (android.os.SystemClock.elapsedRealtime() - t > 500L) return
    val v = event.values
    trial?.let { test ->
      val before = test.hits
      when (event.sensor.type) {
        Sensor.TYPE_GYROSCOPE -> test.gyro(v[0], v[1], v[2], t)
        Sensor.TYPE_LINEAR_ACCELERATION -> test.accel(v[0], v[1], v[2], t)
      }
      if (before != test.hits) counter.text = test.hits.toString()
      return
    }
    val session = training ?: return
    val before = session.stage
    val n = session.progress
    when (event.sensor.type) {
      Sensor.TYPE_GYROSCOPE -> session.gyro(v[0], v[1], v[2], t)
      Sensor.TYPE_LINEAR_ACCELERATION -> session.accel(v[0], v[1], v[2], t)
    }
    if (session.stage == before && n == session.progress) return
    when (session.stage) {
      PinchCalibration.Stage.READY -> {
        prefs.edit().putString(SakuraPinchSensorService.PROFILE, session.result!!.encode()).apply()
        menu(session.message)
      }
      PinchCalibration.Stage.FAILED -> menu(session.message)
      else -> {
        instruction.text = session.message
        val goal = if (session.stage == PinchCalibration.Stage.LEARN) 5 else 2
        counter.text = "${session.progress} / $goal"
      }
    }
  }

  override fun onAccuracyChanged(sensor: Sensor?, accuracy: Int) = Unit
}
