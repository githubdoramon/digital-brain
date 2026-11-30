package expo.modules.digitalbrainruntime

import android.content.Context
import android.os.Build
import android.util.TypedValue
import android.net.Uri
import android.view.View
import android.widget.RemoteViews
import org.json.JSONObject
import java.time.OffsetDateTime
import java.time.LocalDate
import java.time.ZoneId
import java.time.format.DateTimeFormatter
import java.time.format.DateTimeParseException
import java.util.Locale

/** Keep every visible item actionable, including at small launcher sizes. */
internal class MyDayLayout(private val c: Context, private val id: Int, private val height: Int) {
  private val views = RemoteViews(c.packageName, R.layout.my_day)
  private val date = MyDayWidget.day(c, id)
  private val isToday = date == LocalDate.now()
  private val overdueMode = MyDayWidget.state(c, id).getBoolean("overdue", false)
  private val pages = MyDayWidget.history(c, id)

  private val roomy = height >= 325 && Build.VERSION.SDK_INT >= 31
  private val itemHeight = if (roomy) 52 else 42
  private val groupHeight = if (roomy) 54 else 42

  fun build(data: JSONObject?, pending: Int, error: String?): RemoteViews {
    val signedIn = MyDayWidget.owner(c) != null
    val heading = when {
      overdueMode -> "Overdue"
      isToday -> "Today"
      date == LocalDate.now().plusDays(1) -> "Tomorrow"
      else -> date.format(DateTimeFormatter.ofPattern("EEEE", Locale.getDefault()))
    }
    views.setTextViewText(R.id.my_day_heading, heading)
    visible(R.id.my_day_initial_date, false)
    visible(R.id.my_day_subtitle, true)
    views.setTextViewText(R.id.my_day_subtitle, date.format(DateTimeFormatter.ofPattern("EEE, d MMM", Locale.getDefault())))
    for ((view, op) in listOf(R.id.my_day_prev to "prev", R.id.my_day_next to "next", R.id.my_day_date to "date")) {
      views.setOnClickPendingIntent(view, MyDayWidget.action(c, id, op))
    }
    views.setOnClickPendingIntent(R.id.my_day_add, MyDayWidget.open(c, "todos?due=$date"))
    visible(R.id.my_day_add, signedIn)
    views.removeAllViews(R.id.my_day_body)
    val overdue = data?.optInt("overdue") ?: 0
    val showOverdue = overdueMode || (isToday && overdue > 0)
    val showFooter = pending > 0 || showOverdue
    visible(R.id.my_day_footer, showFooter)
    visible(R.id.my_day_divider, showFooter)
    visible(R.id.my_day_review, pending > 0)
    visible(R.id.my_day_overdue, showOverdue)
    views.setTextViewText(R.id.my_day_review_text, if (pending == 1) "1 item to review  ›" else "$pending items to review  ›")
    views.setOnClickPendingIntent(R.id.my_day_review, MyDayWidget.open(c, "settings/proposed-events"))
    views.setTextViewText(R.id.my_day_overdue, if (overdueMode) "Back to day  ›" else "$overdue overdue  ›")
    views.setOnClickPendingIntent(R.id.my_day_overdue, MyDayWidget.action(c, id, "overdue"))

    val items = data?.optJSONArray("items")
    val count = items?.length() ?: 0
    visible(R.id.my_day_spinner, signedIn && data == null && error == null)
    val message = when {
      !signedIn -> "Sign in to see your day  ›"
      error != null -> error
      data == null -> null
      count == 0 && pages.isNotEmpty() -> "End of list"
      count == 0 && overdueMode -> "No overdue tasks"
      count == 0 -> "No tasks or events for this day"
      else -> null
    }
    visible(R.id.my_day_message, message != null)
    views.setTextViewText(R.id.my_day_message, message.orEmpty())
    views.setOnClickPendingIntent(R.id.my_day_message, if (signedIn) MyDayWidget.action(c, id, "refresh")
      else MyDayWidget.open(c, "home"))
    // Header, vertical padding, footer and optional paging each have fixed dp heights.
    val available = height - 68 - (if (showFooter) 41 else 0) - (if (message != null) 34 else 0)
    val rows = (0 until count).map { items!!.getJSONObject(it) }
    val hasMore = data?.optBoolean("has_more") == true
    val needsPages = pages.isNotEmpty() || hasMore || rowsHeight(rows) > available
    val budget = available - if (needsPages) 32 else 0
    var used = 0
    var shown = 0
    var previous: String? = null
    var group: RemoteViews? = null
    var groupSlot = 0
    for (row in rows) {
      val project = row.optString("project_id", "")
      val newGroup = previous != project
      val rowHeight = itemHeight + if (newGroup) groupHeight else 0
      if (shown > 0 && used + rowHeight > budget) break
      if (newGroup) {
        group?.let { views.addRow(R.id.my_day_body, it, groupSlot++) }
        group = projectGroup(row)
      }
      requireNotNull(group).addRow(R.id.my_day_group_items, itemView(row), shown)
      previous = project
      used += rowHeight
      shown++
    }
    group?.let { views.addRow(R.id.my_day_body, it, groupSlot) }
    val more = shown < count || hasMore
    visible(R.id.my_day_pages, more || pages.isNotEmpty())
    visible(R.id.my_day_back, pages.isNotEmpty())
    visible(R.id.my_day_more, more)
    views.setOnClickPendingIntent(R.id.my_day_back, MyDayWidget.action(c, id, "back"))
    views.setOnClickPendingIntent(R.id.my_day_more, MyDayWidget.action(c, id, "more", ((pages.lastOrNull() ?: 0) + shown).toString()))
    return views
  }

  private fun RemoteViews.addRow(parent: Int, child: RemoteViews, slot: Int) {
    if (Build.VERSION.SDK_INT >= 31) addStableView(parent, child, slot) else addView(parent, child)
  }

  private fun rowsHeight(rows: List<JSONObject>): Int {
    val groups = rows.indices.count { i ->
      i == 0 || rows[i].optString("project_id") != rows[i - 1].optString("project_id")
    }
    return rows.size * itemHeight + groups * groupHeight
  }

  private fun projectGroup(row: JSONObject): RemoteViews {
    val group = RemoteViews(c.packageName, R.layout.my_day_group)
    val linked = !row.isNull("project_id")
    group.setTextViewText(R.id.my_day_project, if (linked) row.getString("project") + "  ›" else "Other")
    group.removeAllViews(R.id.my_day_group_items)
    group.setOnClickPendingIntent(R.id.my_day_group, if (linked)
      MyDayWidget.open(c, "projects/" + Uri.encode(row.getString("project_id"))) else null)
    if (Build.VERSION.SDK_INT >= 31) group.setViewLayoutHeight(R.id.my_day_group, (groupHeight - 8).toFloat(), TypedValue.COMPLEX_UNIT_DIP)
    return group
  }

  private fun itemView(row: JSONObject): RemoteViews {
    val item = RemoteViews(c.packageName, R.layout.my_day_item)
    val task = row.getString("kind") == "task"
    val recordId = row.getString("id")
    val title = row.getString("title")
    val open = MyDayWidget.open(c, (if (task) "todos/" else "events/") + Uri.encode(recordId))
    item.setViewVisibility(R.id.my_day_check, if (task) View.VISIBLE else View.GONE)
    item.setViewVisibility(R.id.my_day_time, if (task) View.GONE else View.VISIBLE)
    item.setViewVisibility(R.id.my_day_due, if (task) View.VISIBLE else View.GONE)
    if (task) {
      item.setTextViewText(R.id.my_day_due, taskDueLabel(row))
      val saving = MyDayWidget.state(c, id).getString("saving", null) == recordId
      item.setTextViewText(R.id.my_day_check, if (saving) "…" else "☐")
      item.setContentDescription(R.id.my_day_check, if (saving) "Completing $title" else "Complete $title")
      item.setOnClickPendingIntent(R.id.my_day_check, MyDayWidget.action(c, id, "done", recordId))
    } else {
      val time = if (row.optBoolean("all_day")) "All day" else eventTime(row.optString("starts"))
      item.setTextViewText(R.id.my_day_time, time)
      item.setOnClickPendingIntent(R.id.my_day_time, open)
    }
    item.setTextViewText(R.id.my_day_title, title)
    item.setOnClickPendingIntent(R.id.my_day_details, open)
    if (Build.VERSION.SDK_INT >= 31) item.setViewLayoutHeight(R.id.my_day_row, itemHeight.toFloat(), TypedValue.COMPLEX_UNIT_DIP)
    return item
  }

  private fun taskDueLabel(row: JSONObject): String {
    if (row.isNull("due_date")) return "No due date"
    val due = try {
      LocalDate.parse(row.getString("due_date"))
    } catch (_: DateTimeParseException) {
      return "Date unavailable"
    }
    val today = LocalDate.now()
    if (due == today) return "Due today"
    if (due == today.plusDays(1)) return "Due tomorrow"
    val pattern = if (due.year == today.year) "d MMM" else "d MMM yyyy"
    return "Due " + due.format(DateTimeFormatter.ofPattern(pattern, Locale.getDefault()))
  }

  private fun eventTime(starts: String): String {
    val instant = try {
      OffsetDateTime.parse(starts).toInstant()
    } catch (_: DateTimeParseException) {
      return "Event"
    }
    if (instant.atZone(ZoneId.systemDefault()).toLocalDate().isBefore(date)) return "Ongoing"
    return android.text.format.DateFormat.getTimeFormat(c).format(java.util.Date.from(instant))
  }

  private fun visible(view: Int, show: Boolean) = views.setViewVisibility(view, if (show) View.VISIBLE else View.GONE)
}
