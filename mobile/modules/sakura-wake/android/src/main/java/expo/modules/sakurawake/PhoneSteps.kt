package expo.modules.sakurawake

import android.app.Activity
import android.app.AlertDialog
import android.content.Context
import android.content.Intent
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.view.WindowManager
import android.widget.Toast

/** App consent is local, independent of normal intents and of the system's service permission. */
internal object PhoneSteps {
  data class Target(val app: AppStep.App, val key: String, val intent: Intent)
  private val main = Handler(Looper.getMainLooper())
  @Volatile private var generation = 0L
  @Volatile var service: SakuraStepService? = null

  fun configured(ctx: Context): Boolean {
    if (Build.VERSION.SDK_INT < 33 || service?.ready() != true) return false
    val allowed = grants(ctx)
    return allowed.isNotEmpty() && AppStep.App.values().any { installed(ctx, it)?.key in allowed }
  }

  private fun prefs(ctx: Context) = ctx.getSharedPreferences("sakura_single_step", Context.MODE_PRIVATE)
  fun grants(ctx: Context) = prefs(ctx).getStringSet("allowed", null).orEmpty()

  @Synchronized fun revoke(ctx: Context) {
    generation++
    if (grants(ctx).isNotEmpty()) prefs(ctx).edit().clear().commit()
    main.post { if (grants(ctx).isEmpty()) service?.stopSteps() }
  }

  @Synchronized private fun save(ctx: Context, epoch: Long, keys: Set<String>): Boolean {
    if (generation != epoch || !PhoneQuick.unlocked(ctx)) return false
    if (keys.isEmpty()) {
      revoke(ctx)
      return true
    }
    generation++
    service?.cancel()
    return prefs(ctx).edit().putStringSet("allowed", keys).commit()
  }

  fun installed(ctx: Context, app: AppStep.App): Target? = runCatching {
    val pm = ctx.packageManager
    val intent = pm.getLaunchIntentForPackage(app.pkg) ?: return null
    val component = intent.component ?: return null
    if (component.packageName != app.pkg || intent.action != Intent.ACTION_MAIN ||
        !intent.hasCategory(Intent.CATEGORY_LAUNCHER)) return null
    val info = pm.getActivityInfo(component, 0)
    val version = pm.getPackageInfo(app.pkg, 0)
    if (!info.enabled || !info.exported || !info.applicationInfo.enabled ||
        version.firstInstallTime <= 0 || version.lastUpdateTime <= 0) return null
    val key = listOf(component.flattenToString(), version.firstInstallTime, version.lastUpdateTime).joinToString(":")
    Target(app, key, intent)
  }.getOrNull()

  fun issue(ctx: Context, target: Target): String? = when {
    Build.VERSION.SDK_INT < 33 -> "Нужен Android 13 или новее"
    target.key !in grants(ctx) -> "Разрешите приложение в настройках Сакуры → «Шаг в приложении»"
    service?.ready() != true -> "Включите «Шаг Сакуры» и назначьте службе системную кнопку специальных возможностей"
    else -> null
  }

  fun begin(host: Activity, target: Target, request: PhoneRequest, step: AppStep): String? {
    val failure = "Условия изменились. Подготовьте шаг заново."
    issue(host, target)?.let { return it }
    val bridge = service ?: return failure
    if (step.app != target.app || installed(host, target.app)?.key != target.key ||
        !PhoneQuick.unlocked(host) || !SakuraNativeTransport.isPhoneRequestActive(request)) return failure
    return try {
      if (!bridge.prepare(target, request, step)) return "Завершите предыдущий шаг или дождитесь его отмены"
      host.startActivity(target.intent)
      null
    } catch (_: RuntimeException) {
      bridge.cancel()
      failure
    }
  }

  private fun show(builder: AlertDialog.Builder) {
    builder.create().apply {
      window?.addFlags(WindowManager.LayoutParams.FLAG_SECURE)
      window?.decorView?.filterTouchesWhenObscured = true
      show()
    }
  }

  fun configure(host: Activity?): Boolean {
    if (Build.VERSION.SDK_INT < 33 || host == null || host.isDestroyed || host.isFinishing) return false
    val epoch = generation
    host.runOnUiThread {
      if (!host.hasWindowFocus() || !PhoneQuick.unlocked(host)) return@runOnUiThread
      val state = if (service?.ready() == true) "Кнопка доступна." else "Кнопка не подключена."
      show(AlertDialog.Builder(host).setTitle("Один шаг в приложении")
        .setMessage("$state\n\nСпецвозможности Android дают службе доступ к интерфейсу. " +
          "Сакура проверяет элементы выбранного приложения только по вашему запросу и нажатию системной кнопки. " +
          "Можно открыть поиск и заполнить пустую строку, прокрутить список или сменить вкладку. " +
          "Содержимое экрана не сохраняется и не отправляется.\n\n" +
          "Выберите приложения, затем включите «Шаг Сакуры» и его кнопку в специальных возможностях Android.")
        .setNegativeButton("Закрыть", null)
        .setNeutralButton("Отключить") { _, _ -> revoke(host) }
        .setPositiveButton("Выбрать") { _, _ ->
          val targets = AppStep.App.values().mapNotNull { installed(host, it) }
          if (targets.isEmpty()) {
            Toast.makeText(host, "Установите YouTube или Википедию", Toast.LENGTH_LONG).show()
            return@setPositiveButton
          }
          val rows = targets.map { it.app.title + "\n" + it.app.pkg }.toTypedArray()
          val checked = BooleanArray(rows.size) { targets[it].key in grants(host) }
          show(AlertDialog.Builder(host).setTitle("Разрешённые приложения")
            .setMultiChoiceItems(rows, checked) { _, i, on -> checked[i] = on }
            .setNegativeButton("Отмена", null)
            .setPositiveButton("Сохранить") { _, _ ->
              val keys = targets.indices.filter { checked[it] }.map { targets[it].key }.toSet()
              val status = when {
                !save(host, epoch, keys) -> "Откройте настройки заново"
                keys.isEmpty() -> "Шаги отключены"
                service?.ready() == true -> "Выбор сохранён"
                else -> "Назначьте «Шагу Сакуры» кнопку специальных возможностей в Android"
              }
              Toast.makeText(host, status, Toast.LENGTH_LONG).show()
            })
        })
    }
    return true
  }
}
