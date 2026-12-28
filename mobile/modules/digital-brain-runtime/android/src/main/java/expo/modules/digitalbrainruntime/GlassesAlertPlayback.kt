package expo.modules.digitalbrainruntime

import android.content.Context
import android.media.AudioAttributes
import android.media.AudioDeviceCallback
import android.media.AudioDeviceInfo
import android.media.AudioFocusRequest
import android.media.AudioFormat
import android.media.AudioManager
import android.media.AudioRouting
import android.media.AudioTrack
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.os.SystemClock

private enum class PlaybackFailure(val code: String, val message: String) {
  DND("playback_dnd", "Do Not Disturb is blocking media audio."),
  NO_OUTPUT("playback_output_unavailable", "Connect your glasses for audio in Bluetooth settings."),
  MUTED("playback_media_muted", "Android media audio is muted."),
  GAIN_ZERO("playback_gain_zero", "Raise the glasses alert volume to hear this test."),
  FOCUS_DENIED("playback_focus_denied", "Android did not grant audio focus."),
  FOCUS_LOST("playback_focus_lost", "Another app took audio focus."),
  ROUTE_REJECTED("playback_route_rejected", "Android rejected the glasses audio output."),
  ROUTE_UNVERIFIED("playback_route_unverified", "Could not verify the glasses audio route."),
  ROUTE_LOST("playback_route_lost", "Glasses audio disconnected."),
  START_FAILED("playback_start_failed", "Could not start glasses audio."),
  WRITE_FAILED("playback_write_failed", "Could not send audio to the glasses."),
  STALLED("playback_stalled", "Glasses audio did not finish playing."),
}

/** One event-driven output. Never falls back to the phone speaker or modifies stream volume. */
internal object GlassesAlertPlayback {
  private val handler = Handler(Looper.getMainLooper())
  private var track: AudioTrack? = null
  private var manager: AudioManager? = null
  private var focus: AudioFocusRequest? = null
  private var routeListener: AudioRouting.OnRoutingChangedListener? = null
  private var devices: AudioDeviceCallback? = null
  private const val FEED_INTERVAL_MS = 20L
  private const val ROUTE_TIMEOUT_MS = 1_500L
  private var feed: Runnable? = null
  private var attempt: Map<String, Any?>? = null
  private val recentAttempts = ArrayDeque<Map<String, Any?>>()
  private var kind: String? = null
  private var speechCompletion: ((Boolean) -> Unit)? = null
  private var speechDiagnostics: Map<String, Any?> = emptyMap()
  fun speechDiagnostics() = speechDiagnostics
  fun playbackDiagnostics() = recentAttempts.toList()
  private var failure: PlaybackFailure? = null
  val lastError: String? get() = failure?.message
  private var lastChime: Long? = null
  fun playing() = kind
  fun chimeAllowed(c: Context) = kind != "speech" && kind !in GlassesFeedbackSound.entries.map { it.key } && GlassesAlertPolicy.shouldChime(true, true, false, false,
    GlassesAlertSettings.phoneInUse(c), kind == "call", SystemClock.elapsedRealtime(), lastChime)

  fun chime(c: Context): Boolean {
    if (!chimeAllowed(c)) return false
    if (!play(c, false, false)) return false
    lastChime = SystemClock.elapsedRealtime()
    return true
  }
  fun call(c: Context): Boolean = if (kind == "call") true else play(c, true, false)
  fun stopCall() { if (kind == "call") stop() }
  fun stopPreview() { if (kind == "preview") stop() }
  fun preview(c: Context, call: Boolean): Boolean {
    check(kind != "call") { "Wait until the incoming call ends" }
    return play(c, call, true)
  }

  fun feedback(c: Context, sound: GlassesFeedbackSound): Boolean {
    if (kind in setOf("call", "speech") || !RuntimeGlasses.alertsReady() || !GlassesAlertSettings.eligible(c)) return false
    return play(c, false, false, sound)
  }

  fun speech(c: Context, audio: GlassesReplyAudio, complete: (Boolean) -> Unit): Boolean {
    if (kind == "call") return false
    stop()
    speechDiagnostics = mapOf("atMs" to System.currentTimeMillis(), "state" to "starting",
      "sampleRate" to audio.sampleRate, "frames" to audio.pcm.size / 2,
      "peak" to GlassesSpeechPlaybackPolicy.peak(audio.pcm), "playedFrames" to 0L,
      "routeVerified" to false)
    if (!play(c, false, false, speech = audio)) {
      speechDiagnostics = speechDiagnostics + mapOf("state" to "failed", "error" to speechFailure())
      return false
    }
    speechCompletion = complete
    return true
  }
  fun stopSpeech() { if (kind == "speech") stop() }
  fun speechFailure(): String = failure?.code ?: "playback_failed"

  private fun play(c: Context, call: Boolean, preview: Boolean, feedback: GlassesFeedbackSound? = null,
                   speech: GlassesReplyAudio? = null): Boolean {
    stop()
    failure = null
    val source = when {
      speech != null -> "speech"
      feedback != null -> feedback.key
      preview && call -> "call_test"
      preview -> "chime_test"
      call -> "call"
      else -> "chime"
    }
    attempt = mapOf("atMs" to System.currentTimeMillis(), "source" to source, "routeVerified" to false)
    if (GlassesAlertSettings.dndBlocksMedia(c)) return fail(PlaybackFailure.DND)
    val device = GlassesAlertSettings.audioDevice(c) ?: return fail(PlaybackFailure.NO_OUTPUT)
    val audio = c.getSystemService(AudioManager::class.java)
    // The volume index belongs to the default media device. Android applies the actual
    // output's volume itself once this track is routed to the glasses.
    if (audio.isStreamMute(AudioManager.STREAM_MUSIC)) return fail(PlaybackFailure.MUTED)
    val config = GlassesAlertSettings.config(c)
    val gainPercent = if (call) config.callVolume else config.chimeVolume
    if (gainPercent == 0) return fail(PlaybackFailure.GAIN_ZERO)
    if (speech != null) speechDiagnostics = speechDiagnostics + mapOf("gainPercent" to gainPercent)
    manager = audio
    val attributes = AudioAttributes.Builder().setUsage(AudioAttributes.USAGE_MEDIA)
      .setContentType(if (speech != null) AudioAttributes.CONTENT_TYPE_SPEECH else AudioAttributes.CONTENT_TYPE_SONIFICATION).build()
    lateinit var request: AudioFocusRequest
    request = AudioFocusRequest.Builder(AudioManager.AUDIOFOCUS_GAIN_TRANSIENT_MAY_DUCK)
      .setAudioAttributes(attributes).setOnAudioFocusChangeListener({ change ->
        if (focus === request && change < 0) fail(PlaybackFailure.FOCUS_LOST)
      }, handler).build()
    focus = request
    val focusResult = try { audio.requestAudioFocus(request) } catch (_: RuntimeException) { AudioManager.AUDIOFOCUS_REQUEST_FAILED }
    if (focusResult != AudioManager.AUDIOFOCUS_REQUEST_GRANTED) return fail(PlaybackFailure.FOCUS_DENIED)
    try {
      val pcm = speech?.pcm ?: if (feedback != null) GlassesAlertTone.feedback(feedback) else
        if (call) GlassesAlertTone.call() else GlassesAlertTone.notification()
      val sampleRate = speech?.sampleRate ?: GlassesAlertTone.SAMPLE_RATE
      val minBuffer = AudioTrack.getMinBufferSize(sampleRate, AudioFormat.CHANNEL_OUT_MONO, AudioFormat.ENCODING_PCM_16BIT)
      if (minBuffer <= 0) return fail(PlaybackFailure.START_FAILED)
      val bufferBytes = maxOf(minBuffer, sampleRate * 2 * 120 / 1000)
      val silence = ByteArray(bufferBytes)
      val created = AudioTrack.Builder().setAudioAttributes(attributes)
        .setAudioFormat(AudioFormat.Builder().setEncoding(AudioFormat.ENCODING_PCM_16BIT)
          .setSampleRate(sampleRate).setChannelMask(AudioFormat.CHANNEL_OUT_MONO).build())
        .setBufferSizeInBytes(bufferBytes).setTransferMode(AudioTrack.MODE_STREAM).build()
      track = created
      kind = if (speech != null) "speech" else feedback?.key ?: if (preview) "preview" else if (call) "call" else "chime"
      if (!created.setPreferredDevice(device)) return fail(PlaybackFailure.ROUTE_REJECTED)
      if (created.setVolume(0f) != AudioTrack.SUCCESS) return fail(PlaybackFailure.START_FAILED)

      val frameLimit = if (call) {
        val duration = if (preview) GlassesAlertTone.CALL_CYCLE_MS * 3L else GlassesAlertPolicy.CALL_TIMEOUT_MS
        duration * sampleRate / 1000L
      } else pcm.size / 2L
      val routeDeadline = SystemClock.elapsedRealtime() + ROUTE_TIMEOUT_MS
      var playbackDeadline = 0L
      var drainDeadline = 0L
      var primingFrames = 0L
      var writtenFrames = 0L
      var verified = false

      fun checkRoute(): Boolean {
        val outputs = if (Build.VERSION.SDK_INT >= 36) created.routedDevices else listOfNotNull(created.routedDevice)
        return when (GlassesAudioRoutePolicy.action(device.id, outputs.map { it.id }, verified)) {
          GlassesAudioRouteAction.STOP -> fail(PlaybackFailure.ROUTE_LOST)
          GlassesAudioRouteAction.WAIT_MUTED -> false
          GlassesAudioRouteAction.PLAY -> true
        }
      }

      fun write(data: ByteArray, offset: Int, bytes: Int): Int {
        val count = created.write(data, offset, bytes, AudioTrack.WRITE_NON_BLOCKING)
        check(count >= 0 && count % 2 == 0)
        return count / 2
      }

      // Prime with silence before starting. Keep the same track running across the
      // transition so the first audible frame cannot be lost to a route restart.
      primingFrames += write(silence, 0, silence.size)
      val routing = AudioRouting.OnRoutingChangedListener {
        if (track === created && verified) {
          try { checkRoute() } catch (_: RuntimeException) { fail(PlaybackFailure.ROUTE_LOST) }
        }
      }
      routeListener = routing
      created.addOnRoutingChangedListener(routing, handler)
      val deviceCallback = object : AudioDeviceCallback() {
        override fun onAudioDevicesRemoved(removed: Array<out AudioDeviceInfo>) {
          if (track === created && removed.any { it.id == device.id }) fail(PlaybackFailure.ROUTE_LOST)
        }
      }
      audio.registerAudioDeviceCallback(deviceCallback, handler)
      devices = deviceCallback
      created.play()
      feed = object : Runnable {
        override fun run() {
          if (track !== created) return
          try {
            val now = SystemClock.elapsedRealtime()
            if (!checkRoute()) {
              if (track !== created) return
              if (now >= routeDeadline) { fail(PlaybackFailure.ROUTE_UNVERIFIED); return }
              primingFrames += write(silence, 0, silence.size)
            } else {
              if (!verified) {
                if (created.setVolume(gainPercent / 100f) != AudioTrack.SUCCESS) {
                  fail(PlaybackFailure.START_FAILED); return
                }
                verified = true
                attempt = attempt?.plus("routeVerified" to true)
                playbackDeadline = now + frameLimit * 1000L / sampleRate + 3000
                if (speech != null) speechDiagnostics = speechDiagnostics + mapOf("state" to "playing", "routeVerified" to true)
              }
              val played = GlassesSpeechPlaybackPolicy.audibleFrames(
                created.playbackHeadPosition.toLong() and 0xffffffffL, primingFrames, writtenFrames)
              if (speech != null) speechDiagnostics = speechDiagnostics + ("playedFrames" to played)
              if (GlassesSpeechPlaybackPolicy.complete(frameLimit, played, verified)) {
                if (drainDeadline == 0L) drainDeadline = now + if (speech != null) 500 else 250
                if (now >= drainDeadline) { finish(); return }
              } else if (now >= playbackDeadline) {
                fail(PlaybackFailure.STALLED); return
              }
              if (writtenFrames < frameLimit) {
                val offset = ((writtenFrames * 2) % pcm.size).toInt()
                val remaining = minOf((frameLimit - writtenFrames) * 2, (pcm.size - offset).toLong())
                writtenFrames += write(pcm, offset, minOf(remaining, bufferBytes.toLong()).toInt())
              } else {
                // Keep the output alive long enough for the final frames to reach Bluetooth.
                write(silence, 0, silence.size)
              }
            }
          } catch (_: RuntimeException) {
            fail(PlaybackFailure.WRITE_FAILED)
            return
          }
          handler.postDelayed(this, FEED_INTERVAL_MS)
        }
      }.also { handler.post(it) }
      return true
    } catch (_: RuntimeException) {
      return fail(PlaybackFailure.START_FAILED)
    }
  }

  private fun finish() {
    if (kind == "speech") speechDiagnostics = speechDiagnostics + ("state" to "completed")
    release(completed = true)
  }

  private fun fail(reason: PlaybackFailure): Boolean {
    failure = reason
    release(completed = false)
    return false
  }

  fun stop() = release(completed = false)

  private fun release(completed: Boolean) {
    val result = if (completed) "completed" else if (failure != null) "failed" else "cancelled"
    attempt?.let {
      if (recentAttempts.size == 20) recentAttempts.removeFirst()
      recentAttempts.addLast(it + mapOf("result" to result, "error" to failure?.code))
    }
    attempt = null
    if (kind == "speech" && !completed) {
      speechDiagnostics = speechDiagnostics + mapOf("state" to result, "error" to failure?.code)
    }
    val complete = speechCompletion; speechCompletion = null
    feed?.let(handler::removeCallbacks); feed = null
    val old = track; track = null; kind = null
    if (old != null) {
      try { old.setVolume(0f) } catch (_: IllegalStateException) { }
      routeListener?.let(old::removeOnRoutingChangedListener)
      try { old.pause(); old.flush() } catch (_: IllegalStateException) { }
      old.release()
    }
    routeListener = null
    val audio = manager
    devices?.let { audio?.unregisterAudioDeviceCallback(it) }; devices = null
    focus?.let { audio?.abandonAudioFocusRequest(it) }; focus = null; manager = null
    complete?.invoke(completed)
  }
}
