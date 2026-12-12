package expo.modules.digitalbrainruntime

import android.content.Context
import com.google.android.gms.auth.api.signin.GoogleSignIn
import java.util.UUID

/** Installed by foreground sign-in from the authenticated backend account response. */
internal object RuntimeAccount {
  data class Binding(val id: String, val subject: String, val storageKey: String, val original: Boolean)

  private fun prefs(c: Context) = c.getSharedPreferences("runtime_account", Context.MODE_PRIVATE)

  fun current(c: Context): Binding? {
    val subject = GoogleSignIn.getLastSignedInAccount(c)?.id ?: return null
    val p = prefs(c).all
    if (p["subject"] != subject) return null
    return Binding(p["id"] as? String ?: return null, subject,
      p["storageKey"] as? String ?: return null, p["original"] == true)
  }

  fun install(c: Context, id: String, subject: String, key: String, original: Boolean) {
    require(GoogleSignIn.getLastSignedInAccount(c)?.id == subject)
    UUID.fromString(id)
    require(key.matches(Regex("[a-f0-9]{64}")))
    check(prefs(c).edit().putString("id", id).putString("subject", subject)
      .putString("storageKey", key).putBoolean("original", original).commit())
  }

  fun clear(c: Context) { prefs(c).edit().clear().commit() }
}
