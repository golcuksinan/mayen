package com.mayen

import android.content.Context
import android.media.AudioDeviceInfo
import android.media.AudioManager
import android.os.SystemClock
import org.json.JSONArray
import org.json.JSONObject
import kotlin.math.roundToInt

private const val SPEAKER_WAIT_MS = 1500L
private const val SPEAKER_POLL_MS = 40L

// Hoparlör yeteneği (§9.7, skills/volume.py, skills/audio_output.py): TV'nin medya sesini
// okur/ayarlar, sessize alır/açar ve bağlı ses çıkışlarını listeler. Android TV normal
// uygulamaya ses çıkışını değiştirtmediği için `set_output` açıkça `unsupported` döner.
class Speaker(context: Context) {
    private val audio = context.getSystemService(AudioManager::class.java)

    fun available(): Boolean = true

    fun handle(action: String, args: JSONObject): Result? = when (action) {
        "get" -> Result.ok(
            JSONObject()
                .put("level", currentPercent())
                .put("muted", audio.isStreamMute(AudioManager.STREAM_MUSIC)),
        )
        "set_volume" -> setVolume(args.getInt("level"))
        "set_muted" -> setMuted(args.getBoolean("muted"))
        "list_outputs" -> listOutputs()
        "set_output" -> Result.unsupported("switching audio outputs is not supported on Android TV")
        else -> null
    }

    private fun setVolume(requested: Int): Result {
        val level = requested.coerceIn(0, 100)
        val before = currentPercent()
        val min = audio.getStreamMinVolume(AudioManager.STREAM_MUSIC)
        val max = audio.getStreamMaxVolume(AudioManager.STREAM_MUSIC)
        val range = (max - min).coerceAtLeast(1)
        val target = min + (level * range / 100.0).roundToInt().coerceIn(0, range)

        audio.setStreamVolume(AudioManager.STREAM_MUSIC, target, AudioManager.FLAG_SHOW_UI)

        val deadline = SystemClock.elapsedRealtime() + SPEAKER_WAIT_MS
        while (audio.getStreamVolume(AudioManager.STREAM_MUSIC) != target &&
            SystemClock.elapsedRealtime() < deadline
        ) {
            Thread.sleep(SPEAKER_POLL_MS)
        }
        val actualRaw = audio.getStreamVolume(AudioManager.STREAM_MUSIC)
        val after = toPercent(actualRaw, min, max)
        val data = JSONObject()
            .put("level", after)
            .put("previous", before)
        if (actualRaw != target) {
            return Result.error("the volume stayed at $after%", data)
        }
        return Result.ok(data)
    }

    private fun setMuted(muted: Boolean): Result {
        val before = audio.isStreamMute(AudioManager.STREAM_MUSIC)
        val direction = if (muted) AudioManager.ADJUST_MUTE else AudioManager.ADJUST_UNMUTE
        audio.adjustStreamVolume(AudioManager.STREAM_MUSIC, direction, AudioManager.FLAG_SHOW_UI)

        val deadline = SystemClock.elapsedRealtime() + SPEAKER_WAIT_MS
        while (audio.isStreamMute(AudioManager.STREAM_MUSIC) != muted &&
            SystemClock.elapsedRealtime() < deadline
        ) {
            Thread.sleep(SPEAKER_POLL_MS)
        }
        val after = audio.isStreamMute(AudioManager.STREAM_MUSIC)
        val data = JSONObject()
            .put("muted", after)
            .put("previous", before)
        if (after != muted) {
            return Result.error("the mute did not change", data)
        }
        return Result.ok(data)
    }

    private fun listOutputs(): Result {
        val outputs = JSONArray()
        for (device in audio.getDevices(AudioManager.GET_DEVICES_OUTPUTS)) {
            val kind = outputKind(device.type) ?: continue
            val product = device.productName?.toString()?.trim().orEmpty()
            val name = if (product.isNotEmpty()) "$product ($kind)" else kind
            outputs.put(
                JSONObject()
                    .put("id", "${kind}_${device.id}")
                    .put("name", name)
                    .put("current", device.type == AudioDeviceInfo.TYPE_BUILTIN_SPEAKER),
            )
        }
        return Result.ok(JSONObject().put("outputs", outputs))
    }

    private fun currentPercent(): Int {
        val min = audio.getStreamMinVolume(AudioManager.STREAM_MUSIC)
        val max = audio.getStreamMaxVolume(AudioManager.STREAM_MUSIC)
        val current = audio.getStreamVolume(AudioManager.STREAM_MUSIC)
        return toPercent(current, min, max)
    }

    private fun toPercent(value: Int, min: Int, max: Int): Int {
        val range = (max - min).coerceAtLeast(1)
        return ((value - min) * 100.0 / range).roundToInt().coerceIn(0, 100)
    }

    private fun outputKind(type: Int): String? = when (type) {
        AudioDeviceInfo.TYPE_BUILTIN_SPEAKER -> "speaker"
        AudioDeviceInfo.TYPE_HDMI -> "hdmi"
        AudioDeviceInfo.TYPE_HDMI_ARC -> "hdmi_arc"
        AudioDeviceInfo.TYPE_HDMI_EARC -> "hdmi_earc"
        AudioDeviceInfo.TYPE_LINE_DIGITAL -> "optical"
        AudioDeviceInfo.TYPE_BLUETOOTH_A2DP -> "bluetooth"
        AudioDeviceInfo.TYPE_BLE_HEADSET, AudioDeviceInfo.TYPE_BLE_SPEAKER -> "ble_audio"
        AudioDeviceInfo.TYPE_USB_DEVICE, AudioDeviceInfo.TYPE_USB_HEADSET -> "usb"
        AudioDeviceInfo.TYPE_WIRED_HEADPHONES, AudioDeviceInfo.TYPE_WIRED_HEADSET -> "wired"
        else -> null
    }
}
