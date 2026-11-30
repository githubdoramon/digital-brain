package expo.modules.digitalbrainruntime

import android.app.DatePickerDialog
import android.app.Activity
import android.app.PendingIntent
import android.appwidget.AppWidgetManager
import android.appwidget.AppWidgetProvider
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.content.res.Configuration
import android.net.Uri
import android.os.Bundle
import androidx.work.ExistingWorkPolicy
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.WorkManager
import androidx.work.workDataOf
import org.json.JSONObject
import java.time.LocalDate
import java.time.ZoneId
import java.util.UUID

/** Each pinned instance owns its selected day and page. A null day follows local midnight. */
class MyDayWidget : AppWidgetProvider() {
  override fun onUpdate(context: Context, manager: AppWidgetManager, ids: IntArray) {
    ids.forEach { refresh(context, it) }
  }

  override fun onAppWidgetOptionsChanged(c: Context, manager: AppWidgetManager, id: Int, options: Bundle) {
    refresh(c, id)
  }

  override fun onDeleted(c: Context, ids: IntArray) {
    synchronized(MyDayWidget::class.java) {
      for (id in ids) {
        state(c, id).edit().clear().apply()
        WorkManager.getInstance(c).cancelUniqueWork("my-day-read-$id")
      }
    }
  }

  override fun onReceive(c: Context, intent: Intent) {
    when (intent.action) {
      Intent.ACTION_DATE_CHANGED, Intent.ACTION_TIMEZONE_CHANGED -> refreshAll(c)
      ACTION -> synchronized(MyDayWidget::class.java) {
        val id = intent.getIntExtra("widget", -1)
        if (!validAction(c, id, intent)) {
          if (id in ids(c)) refresh(c, id)
          return
        }
        val state = state(c, id)
        val date = day(c, id)
        when (intent.getStringExtra("op")) {
          "prev" -> select(c, id, date.minusDays(1))
          "next" -> select(c, id, date.plusDays(1))
          "overdue" -> {
            state.edit().putBoolean("overdue", !state.getBoolean("overdue", false))
              .remove("pages").apply()
            refresh(c, id)
          }
          "more", "back" -> {
            val pages = history(c, id).toMutableList()
            if (intent.getStringExtra("op") == "more") {
              pages.add(intent.getIntExtra("offset", 0))
            } else if (pages.isNotEmpty()) pages.removeAt(pages.lastIndex)
            state.edit().putString("pages", pages.joinToString(",")).apply()
            refresh(c, id)
          }
          "done" -> {
            val task = intent.getStringExtra("task") ?: return
            state.edit().putString("saving", task).remove("error").apply()
            render(c, id)
            val work = OneTimeWorkRequestBuilder<MyDayWorker>().setInputData(workDataOf(
              "widget" to id, "session" to session(c), "task" to task,
            )).build()
            WorkManager.getInstance(c).enqueueUniqueWork("my-day-done-${session(c)}-$task", ExistingWorkPolicy.KEEP, work)
          }
          "refresh" -> refresh(c, id)
        }
      }
      else -> super.onReceive(c, intent)
    }
  }

  companion object {
    private const val ACTION = "digitalbrain.widget.MY_DAY"
    internal fun ids(c: Context) = AppWidgetManager.getInstance(c).getAppWidgetIds(ComponentName(c, MyDayWidget::class.java))
    private fun account(c: Context) = c.getSharedPreferences("my_day_account", Context.MODE_PRIVATE)
    internal fun state(c: Context, id: Int) = c.getSharedPreferences("my_day_widget_$id", Context.MODE_PRIVATE)
    internal fun session(c: Context) = account(c).getString("session", "").orEmpty()
    internal fun owner(c: Context) = account(c).getString("owner", null)
    internal fun day(c: Context, id: Int): LocalDate =
      state(c, id).getString("day", null)?.let(LocalDate::parse) ?: LocalDate.now()
    internal fun history(c: Context, id: Int) =
      state(c, id).getString("pages", "").orEmpty().split(",").mapNotNull(String::toIntOrNull)
    internal fun key(c: Context, id: Int) = listOf(day(c, id), ZoneId.systemDefault(),
      state(c, id).getBoolean("overdue", false), history(c, id).lastOrNull() ?: 0).joinToString("|")

    fun setAccount(c: Context, email: String?) = synchronized(MyDayWidget::class.java) {
      if (email != owner(c)) {
        account(c).edit().putString("owner", email).putString("session", UUID.randomUUID().toString()).apply()
        ids(c).forEach { state(c, it).edit().clear().apply() }
      }
      refreshAll(c)
    }

    fun refreshAll(c: Context) = ids(c).forEach { refresh(c, it) }

    internal fun refresh(c: Context, id: Int) = synchronized(MyDayWidget::class.java) {
      val readId = UUID.randomUUID().toString()
      state(c, id).edit().putString("read", readId).remove("error").apply()
      render(c, id)
      if (owner(c) != null) {
        val work = OneTimeWorkRequestBuilder<MyDayWorker>().setInputData(workDataOf(
          "widget" to id, "session" to session(c), "read" to readId, "key" to key(c, id),
          "day" to day(c, id).toString(), "zone" to ZoneId.systemDefault().id,
          "overdue" to state(c, id).getBoolean("overdue", false), "offset" to (history(c, id).lastOrNull() ?: 0),
        )).build()
        WorkManager.getInstance(c).enqueueUniqueWork("my-day-read-$id", ExistingWorkPolicy.REPLACE, work)
      }
    }

    internal fun select(c: Context, id: Int, date: LocalDate) = synchronized(MyDayWidget::class.java) {
      if (date.year !in 2..9998) return@synchronized
      state(c, id).edit().putString("day", date.takeUnless { it == LocalDate.now() }?.toString())
        .putBoolean("overdue", false).remove("pages").apply()
      refresh(c, id)
    }

    internal fun validAction(c: Context, id: Int, intent: Intent) =
      id in ids(c) && owner(c) != null && intent.getStringExtra("session") == session(c) &&
        intent.getStringExtra("key") == key(c, id)

    internal fun action(c: Context, id: Int, op: String, value: String = ""): PendingIntent {
      val pick = op == "date"
      val target = if (pick) MyDayDatePicker::class.java else MyDayWidget::class.java
      val key = key(c, id)
      val intent = Intent(c, target).setAction(ACTION).apply {
        data = Uri.Builder().scheme("myday").authority("action").appendPath(id.toString())
          .appendPath(session(c)).appendPath(key).appendPath(op).appendPath(value).build()
        putExtra("widget", id)
        putExtra("key", key)
        putExtra("session", session(c))
        putExtra("op", op)
        if (op == "done") putExtra("task", value)
        if (op == "more") putExtra("offset", value.toInt())
      }
      val flags = PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT
      return if (pick) PendingIntent.getActivity(c, id, intent, flags)
      else PendingIntent.getBroadcast(c, id, intent, flags)
    }

    internal fun open(c: Context, path: String): PendingIntent {
      val launch = requireNotNull(c.packageManager.getLaunchIntentForPackage(c.packageName))
      launch.action = Intent.ACTION_VIEW
      launch.data = Uri.parse("${c.packageName}:///$path")
      launch.flags = Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP or Intent.FLAG_ACTIVITY_SINGLE_TOP
      return PendingIntent.getActivity(c, 0, launch, PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT)
    }

    internal fun render(c: Context, id: Int) {
      val manager = AppWidgetManager.getInstance(c)
      val options = manager.getAppWidgetOptions(id)
      val landscape = c.resources.configuration.orientation == Configuration.ORIENTATION_LANDSCAPE
      val height = options.getInt(if (landscape) AppWidgetManager.OPTION_APPWIDGET_MIN_HEIGHT
        else AppWidgetManager.OPTION_APPWIDGET_MAX_HEIGHT, 250)
      val s = state(c, id)
      val cached = s.getString("data", null)?.takeIf {
        s.getString("session", null) == session(c) && owner(c) != null
      }?.let(::JSONObject)
      val dayData = cached?.takeIf { s.getString("key", null) == key(c, id) }
      manager.updateAppWidget(id, MyDayLayout(c, id, height).build(dayData, cached?.optInt("pending") ?: 0,
        s.getString("error", null)))
    }
  }
}

class MyDayDatePicker : Activity() {
  override fun onCreate(savedInstanceState: Bundle?) {
    super.onCreate(savedInstanceState)
    val id = intent.getIntExtra("widget", -1)
    if (!MyDayWidget.validAction(this, id, intent)) { finish(); return }
    val date = MyDayWidget.day(this, id)
    fun choose(value: LocalDate) {
      if (MyDayWidget.validAction(this, id, intent)) MyDayWidget.select(this, id, value)
    }
    val picker = DatePickerDialog(this, { _, y, m, d -> choose(LocalDate.of(y, m + 1, d)) },
      date.year, date.monthValue - 1, date.dayOfMonth)
    picker.setButton(DatePickerDialog.BUTTON_NEUTRAL, "Today") { _, _ -> choose(LocalDate.now()) }
    picker.setOnDismissListener { finish() }
    picker.show()
  }
}
