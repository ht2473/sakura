package expo.modules.sakurawake

import android.annotation.TargetApi
import android.graphics.Rect
import android.os.Build
import android.os.Bundle
import android.text.InputType
import android.text.TextUtils
import android.view.accessibility.AccessibilityNodeInfo as Node

/** Resolve a single known control. Never enumerate the screen, inspect text, or guess coordinates. */
@TargetApi(33)
internal class StepWidget(private val step: AppStep, private val window: Int) {
  private val prefix = step.app.pkg + ":id/"
  private val command = when (step.action) {
    AppStep.Action.SEARCH -> Node.ACTION_SET_TEXT
    AppStep.Action.TAB -> Node.ACTION_CLICK
    AppStep.Action.DOWN -> Node.ACTION_SCROLL_FORWARD
    AppStep.Action.UP -> Node.ACTION_SCROLL_BACKWARD
  }

  private fun visible(node: Node): Boolean {
    if (node.windowId != window || !TextUtils.equals(node.packageName, step.app.pkg) ||
        !node.isEnabled || !node.isVisibleToUser || node.isPassword ||
        (Build.VERSION.SDK_INT >= 34 && node.isAccessibilityDataSensitive)) return false
    val rect = Rect()
    node.getBoundsInScreen(rect)
    return !rect.isEmpty
  }

  private fun eligible(node: Node): Boolean {
    if (!visible(node) || node.actionList.none { it.id == command }) return false
    return when (step.action) {
      AppStep.Action.SEARCH -> node.className?.toString() in setOf("android.widget.EditText", "android.widget.AutoCompleteTextView") &&
        step.acceptsSearchField(node.isFocused, node.isEditable, node.isShowingHintText,
          node.textSelectionStart, node.textSelectionEnd,
          node.inputType and InputType.TYPE_MASK_CLASS == InputType.TYPE_CLASS_TEXT &&
          node.inputType and InputType.TYPE_MASK_VARIATION in setOf(
            InputType.TYPE_TEXT_VARIATION_NORMAL, InputType.TYPE_TEXT_VARIATION_FILTER
          ))
      AppStep.Action.TAB -> !node.isEditable && node.isClickable && !node.isSelected && !node.isChecked
      else -> node.isScrollable && !node.isEditable && node.className?.toString() in
        setOf("androidx.recyclerview.widget.RecyclerView", "android.widget.ListView", "android.widget.ScrollView")
    }
  }

  private fun nodes(root: Node, id: String) = root.findAccessibilityNodeInfosByViewId(prefix + id)
    .filter { it.viewIdResourceName == prefix + id && visible(it) }

  private fun isSearchButton(node: Node): Boolean {
    if (!visible(node) || !node.isClickable || node.isEditable || node.actionList.none { it.id == Node.ACTION_CLICK })
      return false
    if (step.acceptsSearchButton(node.viewIdResourceName, node.contentDescription)) return true
    if (step.app != AppStep.App.WIKI || node.isSelected || node.isChecked) return false
    val bar = node.getParent(0) ?: return false
    return visible(bar) && step.acceptsSearchTab(bar.viewIdResourceName, node.contentDescription)
  }

  fun searchButton(root: Node): Node? {
    if (step.action != AppStep.Action.SEARCH || !visible(root) ||
        step.app.search.any { nodes(root, it).isNotEmpty() } ||
        root.findFocus(Node.FOCUS_INPUT)?.isEditable == true) return null
    val icons = step.searchButtons.flatMap { nodes(root, it) }.filter(::isSearchButton)
    if (icons.isNotEmpty() || step.app != AppStep.App.WIKI) return icons.singleOrNull()
    // Wikipedia also exposes Search as a dedicated bottom navigation tab.
    val bar = nodes(root, step.app.bar).singleOrNull() ?: return null
    if (bar.childCount !in 1..8) return null
    return (0 until bar.childCount).mapNotNull { bar.getChild(it, 0) }.singleOrNull(::isSearchButton)
  }

  fun openSearch(node: Node) = node.refresh() && isSearchButton(node) && node.performAction(Node.ACTION_CLICK)

  fun target(root: Node): Node? {
    if (!visible(root)) return null
    val ids = when (step.action) {
      AppStep.Action.SEARCH -> step.app.search
      AppStep.Action.TAB -> setOf(checkNotNull(step.tab).id)
      else -> step.app.lists
    }
    val candidates = ids.flatMap { nodes(root, it) }
    if (candidates.isNotEmpty()) return candidates.singleOrNull()?.takeIf(::eligible)
    // Some releases expose the fixed navigation bar with labelled children, not individual IDs.
    val tab = step.tab ?: return null
    val bar = nodes(root, step.app.bar).singleOrNull() ?: return null
    if (bar.childCount !in 1..8) return null
    return (0 until bar.childCount).mapNotNull { bar.getChild(it, 0) }.singleOrNull { child ->
      visible(child) && tab.labels.any { TextUtils.equals(it, child.contentDescription) }
    }?.takeIf(::eligible)
  }

  fun apply(node: Node): Boolean {
    if (!node.refresh() || !eligible(node)) return false
    val id = node.viewIdResourceName
    when (step.action) {
      AppStep.Action.SEARCH -> if (step.app.search.none { id == prefix + it }) return false
      AppStep.Action.DOWN, AppStep.Action.UP -> if (step.app.lists.none { id == prefix + it }) return false
      AppStep.Action.TAB -> {
        val tab = checkNotNull(step.tab)
        if (id != prefix + tab.id) {
          val bar = node.getParent(0) ?: return false
          if (!visible(bar) || bar.viewIdResourceName != prefix + step.app.bar ||
              tab.labels.none { TextUtils.equals(it, node.contentDescription) }) return false
        }
      }
    }
    val args = if (step.action == AppStep.Action.SEARCH) Bundle().apply {
      putCharSequence(Node.ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE, step.query)
    } else null
    return node.performAction(command, args)
  }

  fun verified(node: Node): Boolean {
    if (!node.refresh() || !visible(node)) return false
    return when (step.action) {
      AppStep.Action.SEARCH -> !node.isShowingHintText && node.textSelectionStart == step.query.length &&
        node.textSelectionEnd == step.query.length
      AppStep.Action.TAB -> node.isSelected || node.isChecked
      else -> false
    }
  }
}
