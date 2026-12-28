package expo.modules.sakurawake

import android.accessibilityservice.AccessibilityButtonController
import android.accessibilityservice.AccessibilityService
import android.annotation.TargetApi
import android.content.Intent
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.text.TextUtils
import android.view.accessibility.AccessibilityEvent
import android.view.accessibility.AccessibilityNodeInfo
import android.widget.Toast

/** Opt-in Android button. Events alone can never execute a command. */
@TargetApi(33)
class SakuraStepService : AccessibilityService() {
  private class Pending(val target: PhoneSteps.Target, val request: PhoneRequest, val step: AppStep) {
    val gate = StepWindow(step.app.pkg, SystemClock.uptimeMillis())
    var scrolling: AccessibilityNodeInfo? = null
    var startedScroll = Long.MAX_VALUE
    var search: SearchTransition? = null
  }

  private var pending: Pending? = null
  private val main = Handler(Looper.getMainLooper())
  private val button = object : AccessibilityButtonController.AccessibilityButtonCallback() {
    override fun onClicked(controller: AccessibilityButtonController) {
      val item = pending ?: return
      if (item.gate.spent) return
      runCatching { execute(item) }.onFailure { finish("Шаг не подтверждён. Повторения не будет.") }
    }
  }

  override fun onServiceConnected() {
    if (PhoneSteps.grants(this).isEmpty() || !runCatching { setCacheEnabled(false) }.getOrDefault(false)) {
      disableSelf()
      return
    }
    PhoneSteps.service = this
    accessibilityButtonController.registerAccessibilityButtonCallback(button)
    cancel()
  }

  internal fun ready() = runCatching {
    PhoneSteps.service === this && !isCacheEnabled && accessibilityButtonController.isAccessibilityButtonAvailable
  }.getOrDefault(false)

  private fun listen(item: Pending?) {
    val info = serviceInfo ?: return
    info.packageNames = if (item == null) AppStep.App.values().map { it.pkg }.toTypedArray()
      else arrayOf(item.step.app.pkg)
    info.eventTypes = when {
      item == null -> 0
      item.step.action == AppStep.Action.UP || item.step.action == AppStep.Action.DOWN ->
        AccessibilityEvent.TYPE_WINDOW_STATE_CHANGED or AccessibilityEvent.TYPE_VIEW_SCROLLED
      else -> AccessibilityEvent.TYPE_WINDOW_STATE_CHANGED
    }
    serviceInfo = info
  }

  internal fun prepare(target: PhoneSteps.Target, req: PhoneRequest, step: AppStep): Boolean {
    if (pending != null || !ready() || target.app != step.app || req.action != "phone.ui" || req.quick ||
        !SakuraNativeTransport.isPhoneRequestActive(req) || target.key !in PhoneSteps.grants(this)) return false
    val item = Pending(target, req, step)
    pending = item
    listen(item)
    main.postDelayed(object : Runnable {
      override fun run() {
        if (pending !== item) return
        if (!active(item)) cancel() else main.postDelayed(this, 400)
      }
    }, 400)
    return true
  }

  private fun active(item: Pending) = pending === item && item.gate.valid(SystemClock.uptimeMillis()) &&
    PhoneQuick.unlocked(this) && item.target.key in PhoneSteps.grants(this) &&
    SakuraNativeTransport.isPhoneRequestActive(item.request)

  override fun onAccessibilityEvent(event: AccessibilityEvent?) {
    val item = pending ?: return
    if (event == null || !TextUtils.equals(event.packageName, item.step.app.pkg)) return
    when (event.eventType) {
      AccessibilityEvent.TYPE_WINDOW_STATE_CHANGED -> {
        item.gate.observe(item.step.app.pkg, event.windowId, event.eventTime)
        item.search?.observe(item.step.app.pkg, event.windowId, event.eventTime)
      }
      AccessibilityEvent.TYPE_VIEW_SCROLLED -> {
        val list = item.scrolling ?: return
        if (event.eventTime < item.startedScroll || event.windowId != list.windowId || !active(item)) return
        val moved = if (item.step.action == AppStep.Action.DOWN) event.scrollDeltaY > 0 else event.scrollDeltaY < 0
        if (moved && runCatching { event.getSource(0) == list }.getOrDefault(false))
          finish("Android подтвердил прокрутку списка.")
      }
    }
  }

  private fun execute(item: Pending) {
    val stale = "Нет подходящего окна. Шаг отменён."
    val window = item.gate.take(SystemClock.uptimeMillis(), active(item) && ready()) ?: return finish(stale)
    if (PhoneSteps.installed(this, item.step.app)?.key != item.target.key) return finish(stale)
    // No prefetch or content cache. Only the local accessibility button reaches this point.
    val root = getRootInActiveWindow(0) ?: return finish(stale)
    val widget = StepWidget(item.step, window)
    val direct = widget.target(root)
    val node = direct ?: widget.searchButton(root) ?: return finish("Нет однозначной видимой цели. Шаг отменён.")
    if (!active(item) || !PhoneQuick.claim(this, item.request.id)) return finish(stale)
    if (direct == null) {
      val button = getRootInActiveWindow(0)?.let(widget::searchButton)
      if (button == null || button != node || !active(item)) return finish(stale)
      item.search = SearchTransition(item.step.app.pkg, window, SystemClock.uptimeMillis())
      if (!widget.openSearch(button)) return finish("Не удалось открыть поиск.")
      waitForEditor(item)
      return
    }
    perform(item, widget, node)
  }

  /** Poll only for the pre-approved editor. Never press a second icon or a submit key. */
  private fun waitForEditor(item: Pending) {
    main.postDelayed({
      if (pending !== item) return@postDelayed
      runCatching { checkEditor(item) }.onFailure { finish("Поиск прерван. Повтора не будет.") }
    }, 140)
  }

  private fun checkEditor(item: Pending) {
    if (!active(item) || !ready()) return cancel()
    val search = item.search ?: return cancel()
    val root = getRootInActiveWindow(0) ?: return finish("Поиск прерван. Проверьте окно приложения.")
    val same = TextUtils.equals(root.packageName, item.step.app.pkg)
    val widget = StepWidget(item.step, root.windowId)
    val node = if (same && search.matches(root.windowId)) widget.target(root) else null
    when (search.inspect(SystemClock.uptimeMillis(), same, root.windowId, active(item), node != null)) {
      SearchTransition.Decision.STOP -> finish("Пустое поле поиска не подтверждено. Текст не введён.")
      SearchTransition.Decision.WAIT -> waitForEditor(item)
      SearchTransition.Decision.READY -> {
        item.search = null
        if (PhoneSteps.installed(this, item.step.app)?.key != item.target.key) return cancel()
        perform(item, widget, checkNotNull(node))
      }
    }
  }

  private fun perform(item: Pending, widget: StepWidget, node: AccessibilityNodeInfo) {
    val fresh = getRootInActiveWindow(0)?.let(widget::target)
    if (fresh == null || fresh != node || !active(item)) return finish("Окно изменилось. Шаг отменён.")
    val scroll = item.step.action == AppStep.Action.UP || item.step.action == AppStep.Action.DOWN
    if (scroll) {
      item.scrolling = fresh
      item.startedScroll = SystemClock.uptimeMillis()
    }
    if (!widget.apply(fresh)) return finish("Приложение отклонило действие.")
    main.postDelayed({
      if (pending !== item) return@postDelayed
      if (!active(item)) return@postDelayed cancel()
      val verified = !scroll && runCatching {
        val current = getRootInActiveWindow(0)
        current != null && current.windowId == fresh.windowId &&
          TextUtils.equals(current.packageName, item.step.app.pkg) && widget.verified(fresh)
      }.getOrDefault(false)
      finish(when {
        !verified -> "Результат не подтверждён. Проверьте экран. Повторения не будет."
        item.step.action == AppStep.Action.SEARCH -> "Поле заполнено. Проверьте запрос на экране."
        else -> "Вкладка выбрана."
      })
    }, if (scroll) 1500 else 600)
  }

  private fun finish(message: String) {
    cancel()
    if (PhoneQuick.unlocked(this)) Toast.makeText(this, message, Toast.LENGTH_LONG).show()
  }

  internal fun cancel() {
    pending = null
    main.removeCallbacksAndMessages(null)
    if (PhoneSteps.service === this) listen(null)
  }

  internal fun stopSteps() {
    cancel()
    disableSelf()
  }

  override fun onInterrupt() = cancel()

  override fun onDestroy() {
    if (PhoneSteps.service === this) PhoneSteps.service = null
    cancel()
    super.onDestroy()
  }

  override fun onUnbind(intent: Intent?): Boolean {
    if (PhoneSteps.service === this) PhoneSteps.service = null
    cancel()
    accessibilityButtonController.unregisterAccessibilityButtonCallback(button)
    return super.onUnbind(intent)
  }
}
