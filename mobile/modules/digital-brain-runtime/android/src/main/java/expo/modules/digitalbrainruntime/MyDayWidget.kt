package expo.modules.digitalbrainruntime

import android.app.DatePickerDialog
import android.app.AlarmManager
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
import android.os.PowerManager
import android.os.SystemClock
import androidx.work.ExistingPeriodicWorkPolicy
import androidx.work.ExistingWorkPolicy
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.PeriodicWorkRequestBuilder
import androidx.work.WorkManager
import androidx.work.workDataOf
import org.json.JSONException
import org.json.JSONObject
import java.time.LocalDate
import java.time.ZoneId
import java.util.UUID
import java.util.concurrent.TimeUnit

/** Each pinned instance owns its selected day. A null day follows local midnight. */
class MyDayWidget : AppWidgetProvider() {
  override fun onUpdate(context: Context, manager: AppWidgetManager, ids: IntArray) {
    syncRefreshSchedule(context)
    // A host requesting a full update can be displaying the initial layout again.
    ids.forEach { refresh(context, it, hostRequested = true) }
  }

  override fun onAppWidgetOptionsChanged(c: Context, manager: AppWidgetManager, id: Int, options: Bundle) {
    refresh(c, id)
  }

  override fun onDisabled(c: Context) {
    syncRefreshSchedule(c, disable = true)
  }

  override fun onDeleted(c: Context, ids: IntArray) {
    synchronized(MyDayWidget::class.java) {
      for (id in ids) {
        lastPublished.remove(id)
        state(c, id).edit().clear().apply()
        WorkManager.getInstance(c).cancelUniqueWork("my-day-read-$id")
      }
    }
  }

  override fun onReceive(c: Context, intent: Intent) {
    when (intent.action) {
      Intent.ACTION_BOOT_COMPLETED, Intent.ACTION_MY_PACKAGE_REPLACED -> {
        syncRefreshSchedule(c, reset = true)
        ids(c).forEach { refresh(c, it, hostRequested = true) }
      }
      MINUTE -> if (c.getSystemService(PowerManager::class.java).isInteractive) refreshAll(c)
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
              .remove("pages").remove("error").apply()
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
          "refresh" -> refresh(c, id, immediate = true)
        }
      }
      else -> super.onReceive(c, intent)
    }
  }

  companion object {
    // Process-local so a restarted provider always republishes to the launcher.
    private data class WidgetFrame(
      val session: String, val key: String, val today: LocalDate, val height: Int,
      val configuration: Configuration, val clock24: Boolean, val loaded: Boolean,
      val hasRows: Boolean, val pending: Int, val overdue: Int, val error: String?,
    )
    private data class PublishedDay(val frame: WidgetFrame, val data: String?, val saving: String?)
    private val lastPublished = mutableMapOf<Int, PublishedDay>()
    internal const val RETRY_MESSAGE = "Couldn’t refresh · Retry  ↻"
    private const val PERIODIC_REFRESH = "my-day-periodic-refresh"
    private const val MINUTE = "digitalbrain.widget.MY_DAY_MINUTE"
    private const val INTERVAL_MS = 60_000L
    private const val ACTION = "digitalbrain.widget.MY_DAY"
    internal fun ids(c: Context) = AppWidgetManager.getInstance(c).getAppWidgetIds(ComponentName(c, MyDayWidget::class.java))
    private fun account(c: Context) = c.getSharedPreferences("my_day_account", Context.MODE_PRIVATE)
    internal fun state(c: Context, id: Int) = c.getSharedPreferences("my_day_widget_$id", Context.MODE_PRIVATE)
    internal fun session(c: Context) = account(c).getString("session", "").orEmpty()
    internal fun owner(c: Context) = RuntimeAccount.current(c)?.takeIf { it.id == account(c).getString("owner", null) }?.subject
    internal fun day(c: Context, id: Int): LocalDate =
      state(c, id).getString("day", null)?.let(LocalDate::parse) ?: LocalDate.now()
    // Reuse the first page cached by widgets installed before the scrollable agenda.
    internal fun key(c: Context, id: Int) = listOf(day(c, id), ZoneId.systemDefault(),
      state(c, id).getBoolean("overdue", false), 0).joinToString("|")

    private fun syncRefreshSchedule(c: Context, disable: Boolean = false, reset: Boolean = false): Unit = synchronized(MyDayWidget::class.java) {
      val work = WorkManager.getInstance(c)
      val alarm = c.getSystemService(AlarmManager::class.java)
      val intent = Intent(c, MyDayWidget::class.java).setAction(MINUTE)
      val existing = PendingIntent.getBroadcast(c, 0, intent, PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_NO_CREATE)
      if (disable || owner(c) == null || ids(c).isEmpty()) {
        work.cancelUniqueWork(PERIODIC_REFRESH)
        if (existing != null) {
          alarm.cancel(existing)
          existing.cancel()
        }
        return@synchronized
      }

      // Own the background refresh for the lifetime of the widget. With only one-shot
      // reads, WorkManager toggles RescheduleReceiver when the queue drains, which
      // causes Android to reset even an already-populated AppWidgetHostView.
      val periodic = PeriodicWorkRequestBuilder<MyDayPeriodicRefreshWorker>(30, TimeUnit.MINUTES)
        .setInitialDelay(30, TimeUnit.MINUTES).build()
      work.enqueueUniquePeriodicWork(PERIODIC_REFRESH, ExistingPeriodicWorkPolicy.KEEP, periodic)
      if (existing == null || reset) {
        val tick = existing ?: PendingIntent.getBroadcast(c, 0, intent, PendingIntent.FLAG_IMMUTABLE)
        alarm.setRepeating(AlarmManager.ELAPSED_REALTIME, SystemClock.elapsedRealtime() + INTERVAL_MS, INTERVAL_MS, tick)
      }
    }

    internal fun setAccount(c: Context, binding: RuntimeAccount.Binding?) = synchronized(MyDayWidget::class.java) {
      val previous = account(c).getString("owner", null)
      val id = binding?.id
      if (binding != null && previous != null && GlassesMediaStore.hash(previous.lowercase()) == binding.storageKey) {
        account(c).edit().putString("owner", id).apply()
      } else if (id != previous) {
        lastPublished.clear()
        account(c).edit().putString("owner", id).putString("session", UUID.randomUUID().toString()).apply()
        ids(c).forEach { state(c, it).edit().clear().apply() }
      }
      syncRefreshSchedule(c)
      refreshAll(c)
    }

    fun refreshAll(c: Context, immediate: Boolean = false) = ids(c).forEach { refresh(c, it, immediate = immediate) }

    internal fun refresh(c: Context, id: Int, hostRequested: Boolean = false, immediate: Boolean = false): Unit =
      synchronized(MyDayWidget::class.java) {
        if (hostRequested) lastPublished.remove(id)
        render(c, id)
        if (owner(c) == null) return@synchronized

        val prefs = state(c, id)
        val target = key(c, id)
        val sameTarget = prefs.getString("readKey", null) == target
        val now = SystemClock.elapsedRealtime()
        if (!immediate && sameTarget && now - prefs.getLong("readAt", 0L) in 0L until INTERVAL_MS) {
          return@synchronized
        }
        // Keep an already queued or running read valid even if Android delays it past a minute.
        val previous = prefs.getString("read", null)
        val reuse = sameTarget && !immediate && previous != null
        val readId = if (reuse) previous else UUID.randomUUID().toString()
        prefs.edit().putString("read", readId).putString("readKey", target).putLong("readAt", now).apply()
        val work = OneTimeWorkRequestBuilder<MyDayWorker>().setInputData(workDataOf(
          "widget" to id, "session" to session(c), "read" to readId, "key" to target,
          "day" to day(c, id).toString(), "zone" to ZoneId.systemDefault().id,
          "overdue" to prefs.getBoolean("overdue", false),
        )).build()
        val policy = if (reuse) ExistingWorkPolicy.KEEP else ExistingWorkPolicy.REPLACE
        WorkManager.getInstance(c).enqueueUniqueWork("my-day-read-$id", policy, work)
      }

    internal fun select(c: Context, id: Int, date: LocalDate) = synchronized(MyDayWidget::class.java) {
      if (date.year !in 2..9998) return@synchronized
      state(c, id).edit().putString("day", date.takeUnless { it == LocalDate.now() }?.toString())
        .putBoolean("overdue", false).remove("pages").remove("error").apply()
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
      }
      val flags = PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT
      return if (pick) PendingIntent.getActivity(c, id, intent, flags)
      else PendingIntent.getBroadcast(c, id, intent, flags)
    }

    internal fun open(c: Context, path: String): PendingIntent = PendingIntent.getActivity(c, 0, openIntent(c, path),
      PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT)

    internal fun openIntent(c: Context, path: String): Intent {
      val launch = requireNotNull(c.packageManager.getLaunchIntentForPackage(c.packageName))
      launch.action = Intent.ACTION_VIEW
      launch.data = Uri.parse("${c.packageName}:///$path")
      launch.flags = Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP or Intent.FLAG_ACTIVITY_SINGLE_TOP
      return launch
    }

    internal fun render(c: Context, id: Int) = synchronized(MyDayWidget::class.java) {
      val manager = AppWidgetManager.getInstance(c)
      val options = manager.getAppWidgetOptions(id)
      val landscape = c.resources.configuration.orientation == Configuration.ORIENTATION_LANDSCAPE
      val height = options.getInt(if (landscape) AppWidgetManager.OPTION_APPWIDGET_MIN_HEIGHT
        else AppWidgetManager.OPTION_APPWIDGET_MAX_HEIGHT, 250)
      val s = state(c, id)
      val cached = s.getString("data", null)?.takeIf {
        s.getString("session", null) == session(c) && owner(c) != null
      }
      val currentKey = key(c, id)
      val payload = try {
        cached?.let(::JSONObject)?.also { data ->
          // A malformed legacy cache must not reach the launcher's collection factory.
          val rows = data.getJSONArray("items")
          for (index in 0 until rows.length()) {
            val row = rows.getJSONObject(index)
            row.getString("id")
            row.getString("kind")
            row.getString("title")
          }
        }
      } catch (_: JSONException) {
        s.edit().remove("data").putString("error", RETRY_MESSAGE).apply()
        null
      }
      val dayData = cached?.takeIf { payload != null && s.getString("key", null) == currentKey }
      val agenda = payload.takeIf { dayData != null }
      val frame = WidgetFrame(session(c), currentKey, LocalDate.now(), height,
        Configuration(c.resources.configuration), android.text.format.DateFormat.is24HourFormat(c),
        agenda != null, (agenda?.optJSONArray("items")?.length() ?: 0) > 0, payload?.optInt("pending") ?: 0,
        agenda?.optInt("overdue") ?: 0, s.getString("error", null))
      val state = PublishedDay(frame, dayData, s.getString("saving", null))
      val previous = lastPublished[id]
      if (frame != previous?.frame) {
        // A new adapter binding reads the current snapshot. Also invalidating the old
        // binding can asynchronously republish yesterday's entire widget on newer hosts.
        val views = MyDayLayout(c, id, height).build(agenda, frame.pending, frame.error)
        manager.updateAppWidget(id, views)
      } else if (state != previous && frame.hasRows) {
        @Suppress("DEPRECATION")
        manager.notifyAppWidgetViewDataChanged(id, MyDayLayout.listId(day(c, id), s.getBoolean("overdue", false)))
      }
      lastPublished[id] = state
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
