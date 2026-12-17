package ru.sakura.mobile.wear

import android.app.Activity
import android.content.Context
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

  override fun onStart() {
    super.onStart()
    SakuraPinchSensorService.configuring = true
    SakuraPinchSensorService.sync(this)
  }

  override fun onStop() {
    if (training != null) menu("Калибровка отменена")
    SakuraPinchSensorService.configuring = false
    SakuraPinchSensorService.sync(this)
    super.onStop()
  }

  private fun page() {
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
    training = null
    window.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
    page()
    label("Двойная щепотка", 15f)
    val profile = PinchProfile.decode(prefs.getString(SakuraPinchSensorService.PROFILE, null))
    label(note.ifBlank { if (profile == null) "Базовый профиль" else "Личный профиль" }, 12f)
    if (!SakuraLinkClient.latestTelemetry.watchGestureEnabled) label("Жест выключен на телефоне", 12f)
    button("Калибровка", true) { prepare() }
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

  private fun prepare() {
    page()
    label("Как выполнить жест", 15f)
    label("Дважды соедините большой и указательный пальцы. Между парами делайте паузу 2 секунды. Следите за счётчиком.", 13f)
    button("Начать", true) {
      val mgr = sensors
      val acc = mgr?.getDefaultSensor(Sensor.TYPE_LINEAR_ACCELERATION)
      val gyro = mgr?.getDefaultSensor(Sensor.TYPE_GYROSCOPE)
      if (mgr == null || acc == null || gyro == null ||
          !mgr.registerListener(this, gyro, 10_000) || !mgr.registerListener(this, acc, 10_000)) {
        menu("Датчики недоступны")
        return@button
      }
      window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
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
    val session = training ?: return
    val t = event.timestamp / 1_000_000L
    val v = event.values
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
