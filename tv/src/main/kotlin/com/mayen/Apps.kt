package com.mayen

import android.content.ActivityNotFoundException
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.util.Log
import org.json.JSONArray
import org.json.JSONObject

private const val TAG = "mayen.tv.apps"

// Uygulama açma yeteneği (§9.4, §9.7, skills/apps.py): çekirdeğin izinli tablosundan gelen
// paket adını (`org.smarttube.stable`) veya açık bileşeni (`pkg/activity`) açar.
class Apps(private val context: Context) {
    fun available(): Boolean = true

    fun handle(action: String, args: JSONObject): Result? {
        if (action != "open") return null
        val entry = args.optString("entry").trim()
        val appName = args.optString("app").ifEmpty { entry }
        if (entry.isEmpty() || entry.startsWith("-")) {
            return Result.error("'$entry' is not a valid Android app entry")
        }
        val intent = resolveIntent(entry)
            ?: return Result.error("'$entry' is not installed on this TV")
        intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_RESET_TASK_IF_NEEDED)
        return try {
            context.startActivity(intent)
            Log.i(TAG, "launched $appName ($entry)")
            Result.ok(
                JSONObject()
                    .put("opened", appName)
                    .put("categories", JSONArray()),
            )
        } catch (e: ActivityNotFoundException) {
            Result.error("'$entry' could not be launched: ${e.message}")
        } catch (e: SecurityException) {
            Result.error("permission denied launching '$entry': ${e.message}")
        }
    }

    private fun resolveIntent(entry: String): Intent? {
        val pm = context.packageManager
        if ('/' in entry) {
            val component = ComponentName.unflattenFromString(entry) ?: return null
            val explicit = Intent(Intent.ACTION_MAIN).setComponent(component)
            return if (pm.resolveActivity(explicit, 0) != null) explicit else null
        }
        return pm.getLeanbackLaunchIntentForPackage(entry)
            ?: pm.getLaunchIntentForPackage(entry)
    }
}
