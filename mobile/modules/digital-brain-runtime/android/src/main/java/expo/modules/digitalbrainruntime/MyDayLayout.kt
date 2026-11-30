package expo.modules.digitalbrainruntime

import android.content.Context
import android.os.Build
import android.view.View
import android.widget.RemoteViews
import org.json.JSONObject
import java.time.LocalDate
import java.time.format.DateTimeFormatter
import java.util.Locale

/** Keep every visible item actionable, including at small launcher sizes. */
internal class MyDayLayout(private val c: Context, private val id: Int, private val height: Int) {
  private val date = MyDayWidget.day(c, id)
  private val isToday = date == LocalDate.now()
  private val overdueMode = MyDayWidget.state(c, id).getBoolean("overdue", false)

  private val views = RemoteViews(c.packageName, R.layout.my_day)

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
    views.removeAllViews(R.id.my_day_list_container)
    if (signedIn && count > 0) {
      val listId = listId(date, overdueMode)
      if (Build.VERSION.SDK_INT >= 31) {
        val list = RemoteViews(c.packageName, R.layout.my_day_list, listId)
        views.addStableView(R.id.my_day_list_container, list, listId)
      } else {
        views.addView(R.id.my_day_list_container, RemoteViews(c.packageName, R.layout.my_day_list))
      }
      @Suppress("DEPRECATION")
      views.setRemoteAdapter(listId, MyDayAgendaService.adapter(c, id, height))
      views.setPendingIntentTemplate(listId, MyDayRowAction.template(c, id))
    }
    visible(R.id.my_day_spinner, signedIn && data == null && error == null)
    val message = when {
      !signedIn -> "Sign in to see your day  ›"
      error != null -> error
      data == null -> null
      count == 0 && overdueMode -> "No overdue tasks"
      count == 0 -> "No tasks or events for this day"
      else -> null
    }
    visible(R.id.my_day_message, message != null)
    views.setTextViewText(R.id.my_day_message, message.orEmpty())
    views.setOnClickPendingIntent(R.id.my_day_message, if (signedIn) MyDayWidget.action(c, id, "refresh")
      else MyDayWidget.open(c, "home"))
    return views
  }

  companion object {
    // Launchers restore a ListView's scroll position by view ID. Keep it for this agenda only.
    fun listId(date: LocalDate, overdue: Boolean): Int {
      if (Build.VERSION.SDK_INT < 31) return R.id.my_day_list
      val dayIndex = date.toEpochDay() - LocalDate.of(1, 1, 1).toEpochDay() + 1
      return dayIndex.toInt() * 2 + if (overdue) 1 else 0
    }
  }

  private fun visible(view: Int, show: Boolean) = views.setViewVisibility(view, if (show) View.VISIBLE else View.GONE)
}
