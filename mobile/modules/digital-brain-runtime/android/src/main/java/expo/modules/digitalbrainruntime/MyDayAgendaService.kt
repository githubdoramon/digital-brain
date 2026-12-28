package expo.modules.digitalbrainruntime

import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.Build
import android.util.TypedValue
import android.view.View
import android.widget.RemoteViews
import android.widget.RemoteViewsService
import org.json.JSONArray
import org.json.JSONException
import org.json.JSONObject
import java.time.LocalDate
import java.time.OffsetDateTime
import java.time.ZoneId
import java.time.format.DateTimeFormatter
import java.time.format.DateTimeParseException
import java.util.Locale
import java.util.UUID

/** Android recycles these rows as the launcher scrolls. The worker owns all network reads. */
class MyDayAgendaService : RemoteViewsService() {
  override fun onGetViewFactory(intent: Intent): RemoteViewsFactory = AgendaRows(applicationContext, intent)

  companion object {
    fun adapter(c: Context, id: Int, height: Int): Intent {
      val session = MyDayWidget.session(c)
      val key = MyDayWidget.key(c, id)
      val roomy = height >= 325 && Build.VERSION.SDK_INT >= 31
      return Intent(c, MyDayAgendaService::class.java).apply {
        // Android shares factories by Intent.filterEquals, which ignores extras.
        data = Uri.Builder().scheme("myday").authority("agenda").appendPath(id.toString())
          .appendPath(session).appendPath(key).appendPath(UUID.randomUUID().toString()).build()
        putExtra("widget", id)
        putExtra("session", session)
        putExtra("key", key)
        putExtra("roomy", roomy)
      }
    }
  }
}

internal fun highlightDueTask(row: JSONObject, selectedDay: LocalDate, today: LocalDate): Boolean {
  if (row.optString("kind") != "task") return false
  val due = taskDueDate(row) ?: return false
  return due == selectedDay || !due.isAfter(today)
}

private fun taskDueDate(row: JSONObject): LocalDate? = try {
  LocalDate.parse(row.optString("due_date"))
} catch (_: DateTimeParseException) {
  null
}

private class AgendaRows(private val c: Context, private val intent: Intent) : RemoteViewsService.RemoteViewsFactory {
  private val id = intent.getIntExtra("widget", -1)
  private val roomy = intent.getBooleanExtra("roomy", false)
  private var rows = JSONArray()
  private var saving: String? = null
  private var date = LocalDate.now()

  override fun onCreate() = onDataSetChanged()
  override fun onDataSetChanged() {
    synchronized(MyDayWidget::class.java) {
      val state = MyDayWidget.state(c, id)
      val readable = MyDayWidget.validAction(c, id, intent) &&
        state.getString("session", null) == intent.getStringExtra("session") &&
        state.getString("key", null) == intent.getStringExtra("key")
      val cached = if (readable) state.getString("data", null) else null
      rows = try {
        cached?.let { JSONObject(it).optJSONArray("items") } ?: JSONArray()
      } catch (_: JSONException) {
        JSONArray()
      }
      date = MyDayWidget.day(c, id)
      saving = state.getString("saving", null)
    }
  }

  override fun onDestroy() { rows = JSONArray() }
  override fun getCount() = rows.length()
  override fun getViewTypeCount() = 1
  override fun getLoadingView(): RemoteViews? = null
  override fun hasStableIds() = true

  override fun getItemId(position: Int): Long {
    val row = rows.optJSONObject(position) ?: return -1L
    return UUID.nameUUIDFromBytes(agendaRowKey(row).toByteArray(Charsets.UTF_8)).mostSignificantBits
  }

  override fun getViewAt(position: Int): RemoteViews? {
    val row = rows.optJSONObject(position) ?: return null
    val item = RemoteViews(c.packageName, R.layout.my_day_group)
    val project = row.optString("project_id")
    val startGroup = position == 0 || rows.optJSONObject(position - 1)?.optString("project_id") != project
    val linked = !row.isNull("project_id")
    item.setViewVisibility(R.id.my_day_group, if (startGroup) View.VISIBLE else View.GONE)
    item.setTextViewText(R.id.my_day_project, if (linked) row.optString("project") + "  ›" else "Other")
    item.setOnClickFillInIntent(R.id.my_day_group, if (linked) action("project", project) else Intent())
    val task = row.optString("kind") == "task"
    val record = row.optString("id")
    val title = row.optString("title")
    val open = action(if (task) "task" else "event", record)
    item.setViewVisibility(R.id.my_day_check, if (task) View.VISIBLE else View.GONE)
    item.setViewVisibility(R.id.my_day_due, if (task) View.VISIBLE else View.GONE)
    item.setViewVisibility(R.id.my_day_time, if (task) View.GONE else View.VISIBLE)
    val today = LocalDate.now()
    val highlighted = highlightDueTask(row, date, today)
    // Reset both properties for recycled task and event views.
    item.setInt(R.id.my_day_row, "setBackgroundColor",
      if (highlighted) 0xFFFFE2CF.toInt() else android.graphics.Color.TRANSPARENT)
    item.setTextColor(R.id.my_day_due, if (highlighted) 0xFF853018.toInt() else 0xFF594B44.toInt())
    if (task) {
      item.setTextViewText(R.id.my_day_check, if (saving == record) "…" else "☐")
      item.setContentDescription(R.id.my_day_check, if (saving == record) "Completing $title" else "Complete $title")
      item.setTextViewText(R.id.my_day_due, (if (highlighted) "●  " else "") + taskDueLabel(row, today))
      item.setOnClickFillInIntent(R.id.my_day_check, action("done", record))
    } else {
      item.setTextViewText(R.id.my_day_time, if (row.optBoolean("all_day")) "All day" else eventTime(row.optString("starts")))
      item.setOnClickFillInIntent(R.id.my_day_time, open)
    }
    item.setTextViewText(R.id.my_day_title, title)
    item.setOnClickFillInIntent(R.id.my_day_details, open)
    if (roomy && Build.VERSION.SDK_INT >= 31) {
      item.setViewLayoutHeight(R.id.my_day_row, 52f, TypedValue.COMPLEX_UNIT_DIP)
      item.setViewLayoutHeight(R.id.my_day_group, 54f, TypedValue.COMPLEX_UNIT_DIP)
    }
    return item
  }

  private fun action(op: String, record: String) = Intent().putExtra("rowOp", op).putExtra("record", record)
  private fun taskDueLabel(row: JSONObject, today: LocalDate): String {
    if (row.isNull("due_date")) return "No due date"
    val due = taskDueDate(row) ?: return "Date unavailable"
    if (due == today) return "Due today"
    if (due == today.plusDays(1)) return "Due tomorrow"
    val pattern = if (due.year == today.year) "d MMM" else "d MMM yyyy"
    val label = if (due.isBefore(today)) "Overdue · " else "Due "
    return label + due.format(DateTimeFormatter.ofPattern(pattern, Locale.getDefault()))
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
}
