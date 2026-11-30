package expo.modules.digitalbrainruntime

import android.app.Activity
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.Build
import android.os.Bundle

/** A collection has one click template. Dispatch the clicked control to its original action. */
class MyDayRowAction : Activity() {
  override fun onCreate(savedInstanceState: Bundle?) {
    super.onCreate(savedInstanceState)
    try {
      val id = intent.getIntExtra("widget", -1)
      if (!MyDayWidget.validAction(this, id, intent)) return
      val record = intent.getStringExtra("record")?.takeIf { it.isNotEmpty() } ?: return
      when (intent.getStringExtra("rowOp")) {
        "done" -> MyDayWidget.action(this, id, "done", record).send()
        "task" -> startActivity(MyDayWidget.openIntent(this, "todos/" + Uri.encode(record)))
        "event" -> startActivity(MyDayWidget.openIntent(this, "events/" + Uri.encode(record)))
        "project" -> startActivity(MyDayWidget.openIntent(this, "projects/" + Uri.encode(record)))
      }
    } finally {
      finish()
    }
  }

  companion object {
    fun template(c: Context, id: Int): PendingIntent {
      val session = MyDayWidget.session(c)
      val key = MyDayWidget.key(c, id)
      val intent = Intent(c, MyDayRowAction::class.java).apply {
        data = Uri.Builder().scheme("myday").authority("row").appendPath(id.toString())
          .appendPath(session).appendPath(key).build()
        putExtra("widget", id)
        putExtra("session", session)
        putExtra("key", key)
      }
      val mutable = if (Build.VERSION.SDK_INT >= 31) PendingIntent.FLAG_MUTABLE else 0
      return PendingIntent.getActivity(c, id, intent, PendingIntent.FLAG_UPDATE_CURRENT or mutable)
    }
  }
}
