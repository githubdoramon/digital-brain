package expo.modules.digitalbrainruntime

import android.content.Context
import android.net.Uri
import androidx.work.Worker
import androidx.work.WorkerParameters
import org.json.JSONArray
import org.json.JSONObject
import java.net.HttpURLConnection
import java.net.URL

/** Background fallback when Android defers the interactive minute alarm. */
class MyDayPeriodicRefreshWorker(private val c: Context, params: WorkerParameters) : Worker(c, params) {
  override fun doWork(): Result {
    MyDayWidget.refreshAll(c)
    return Result.success()
  }
}

class MyDayWorker(private val c: Context, params: WorkerParameters) : Worker(c, params) {
  private val widget = inputData.getInt("widget", -1)
  private val session = inputData.getString("session")
  private val task = inputData.getString("task")

  private fun currentSession() = session == MyDayWidget.session(c) && MyDayWidget.owner(c) != null
  private fun currentRead() = currentSession() && widget in MyDayWidget.ids(c) &&
    inputData.getString("key") == MyDayWidget.key(c, widget) &&
    inputData.getString("read") == MyDayWidget.state(c, widget).getString("read", null)

  override fun doWork(): Result {
    val owner = MyDayWidget.owner(c) ?: return Result.success()
    if (!currentSession() || (task == null && !currentRead())) return Result.success()
    try {
      val config = requireNotNull(RuntimeLocationUploadConfigStore.load(c))
      val token = RuntimeGoogleIdTokenProvider.getFreshIdToken(c, config.googleWebClientId, owner) ?: throw AccessDenied()
      if (!currentSession() || isStopped) return Result.success()
      if (task != null) {
        // After process death the first request may already have reached the server.
        if (runAttemptCount == 0) request(config.apiBaseUrl, "todos/${Uri.encode(task)}/status", token, true)
        synchronized(MyDayWidget::class.java) {
          if (currentSession()) {
            clearSaving()
            MyDayWidget.refreshAll(c, immediate = true)
          }
        }
      } else {
        val path = Uri.Builder().path("my-day").appendQueryParameter("day", inputData.getString("day"))
          .appendQueryParameter("include_other_tasks", "true").appendQueryParameter("timezone", inputData.getString("zone"))
          .appendQueryParameter("overdue", inputData.getBoolean("overdue", false).toString()).build()
        val data = readMyDayAgenda { offset ->
          if (isStopped || !currentRead()) return Result.success()
          val page = path.buildUpon().appendQueryParameter("offset", offset.toString()).toString()
          JSONObject(request(config.apiBaseUrl, page, token, false))
        }.toString()
        synchronized(MyDayWidget::class.java) {
          if (currentRead() && !isStopped) {
            MyDayWidget.state(c, widget).edit().putString("data", data).putString("key", inputData.getString("key"))
              .putString("session", session).remove("error").apply()
            MyDayWidget.render(c, widget)
          }
        }
      }
    } catch (error: Exception) {
      synchronized(MyDayWidget::class.java) {
        if (!isStopped && widget in MyDayWidget.ids(c) && currentSession() && (task != null || currentRead())) {
          clearSaving()
          val edit = MyDayWidget.state(c, widget).edit()
          if (error is AccessDenied) edit.remove("data")
          edit.putString("error", if (task != null) "Check task status · Refresh  ↻" else MyDayWidget.RETRY_MESSAGE).apply()
          MyDayWidget.render(c, widget)
        }
      }
    }
    return Result.success()
  }

  private fun clearSaving() {
    if (task == null) return
    for (id in MyDayWidget.ids(c)) {
      val state = MyDayWidget.state(c, id)
      if (state.getString("saving", null) == task) {
        state.edit().remove("saving").apply()
        if (id != widget) MyDayWidget.render(c, id)
      }
    }
  }

  private class AccessDenied : Exception()

  private fun request(base: String, path: String, token: String, complete: Boolean): String {
    val connection = URL("$base/mobile/$path").openConnection() as HttpURLConnection
    try {
      connection.connectTimeout = 10_000
      connection.readTimeout = 15_000
      connection.instanceFollowRedirects = false
      connection.useCaches = false
      connection.setRequestProperty("Authorization", "Bearer $token")
      if (complete) {
        connection.requestMethod = "PATCH"
        connection.doOutput = true
        connection.setRequestProperty("Content-Type", "application/json")
        connection.outputStream.use { it.write("""{"status":"completed"}""".toByteArray()) }
      }
      val status = connection.responseCode
      if (status == 401 || status == 403) throw AccessDenied()
      check(status in 200..299)
      return connection.inputStream.bufferedReader().use { reader ->
        val data = StringBuilder()
        val buffer = CharArray(4096)
        while (true) {
          val read = reader.read(buffer)
          if (read < 0) break
          check(data.length + read <= 512 * 1024)
          data.append(buffer, 0, read)
        }
        data.toString()
      }
    } finally {
      connection.disconnect()
    }
  }
}

internal fun agendaRowKey(row: JSONObject) =
  JSONArray().put(row.opt("project_id")).put(row.getString("kind")).put(row.getString("id")).toString()

// Keep the previous snapshot until every page succeeds. The offset counts server rows,
// including overlaps if a task was inserted between two reads.
internal inline fun readMyDayAgenda(fetch: (Int) -> JSONObject): JSONObject {
  val agenda = fetch(0)
  var page = agenda
  var offset = 0
  val items = JSONArray()
  val seen = HashSet<String>()
  while (true) {
    val batch = page.getJSONArray("items")
    for (index in 0 until batch.length()) {
      val row = batch.getJSONObject(index)
      if (seen.add(agendaRowKey(row))) items.put(row)
    }
    if (!page.getBoolean("has_more")) break
    check(batch.length() > 0)
    offset += batch.length()
    page = fetch(offset)
  }
  return agenda.put("items", items).put("has_more", false)
}
