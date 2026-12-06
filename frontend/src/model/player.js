// The built-in player: one <audio> element shared by the mini player and
// the Now playing view, with its queue, shuffle/repeat, sleep timer and
// OS media controls (Media Session).
import { ref, computed, watch } from 'vue'
import API from '/src/model/api'
import { libraryOnly } from '/src/model/musicPolicy'

import { normalizeTrack } from '/src/lib/library'
import { attachEqualizer, resumeEqualizer } from '/src/model/equalizer'
import { resolveTrackUrl, warmServerCache } from '/src/model/streamResolve'
import {
  normalizationEnabled,
  knownTrackNormalization,
  getTrackNormalization,
  prefetchTrackNormalization,
  applyTrackNormalization,
} from '/src/model/normalization'

const VOLUME_KEY = 'downtify-player-volume'
const LOCAL_VOLUME_KEY = 'downtify-local-player-volume'
const RATE_KEY = 'downtify-player-rate'
const SESSION_KEY = 'downtify-player-session'
const OUTPUT_KEY = 'downtify-audio-output'
// Queues past this size aren't persisted across reloads (localStorage
// quota); the player still works, it just starts empty next time.
const MAX_PERSISTED_TRACKS = 2000

// Matches the `sm` breakpoint the mobile-only volume-UI hiding uses.
// Phones control the actual output level with their hardware volume
// buttons, which scale whatever this element outputs — so the element
// itself is kept at full volume there instead of applying the
// desktop-saved level on top of the hardware one.
const MOBILE_VOLUME_BREAKPOINT_PX = 640

function isMobileViewport() {
  return (
    typeof window !== 'undefined' &&
    window.innerWidth < MOBILE_VOLUME_BREAKPOINT_PX
  )
}

function storage() {
  try {
    return typeof localStorage !== 'undefined' ? localStorage : null
  } catch {
    return null
  }
}

function readSavedVolume(key, fallback) {
  const raw = storage()?.getItem(key)
  if (raw === null || raw === undefined || raw === '') return fallback
  const num = Number(raw)
  return Number.isFinite(num) ? Math.max(0, Math.min(1, num)) : fallback
}

function saveVolumeToStorage(key, value) {
  try {
    storage()?.setItem(key, String(Math.max(0, Math.min(1, value))))
  } catch {
    // ignore
  }
}

function defaultBrowserVolume() {
  return isMobileViewport() ? 1 : readSavedVolume(VOLUME_KEY, 0.85)
}

const playlist = ref([])
const currentIndex = ref(-1)
const isPlaying = ref(false)
const isBuffering = ref(false)
const currentTime = ref(0)
const duration = ref(0)
const volume = ref(
  storage()?.getItem(OUTPUT_KEY) === 'local'
    ? readSavedVolume(LOCAL_VOLUME_KEY, 0.85)
    : defaultBrowserVolume()
)
const isMuted = ref(false)
// Podcast episodes only, for now — music always plays at 1x. Per device,
// like volume, so a listener doesn't have to reset it every episode.
const playbackRate = ref(parseFloat(storage()?.getItem(RATE_KEY) || '1'))
const repeatMode = ref('off') // 'off' | 'all' | 'one'
const shuffle = ref(false)
// Where the queue came from: { type: 'album'|'playlist'|'artist'|
// 'library'|'search', title, route } — shown as "Playing from".
const context = ref(null)
// Sleep timer: epoch ms to stop at, or 'track' to stop after this one.
const sleepAt = ref(null)
const playError = ref('')
// The unstored stream track being resolved right now (a tap, or the
// queue advancing into it) - rows spin on it. Prefetches don't land
// here: they resolve silently one track ahead.
const resolving = ref(null)

// shuffleOrder is a plain array; this makes `upcoming` notice changes.
const shuffleVersion = ref(0)

// Audio output target: 'browser' (default, this device's <audio>) or
// 'local' (server-side Linux ALSA speakers via /api/local-player/*).
const outputTarget = ref('browser')
const localAudioInfo = ref({
  available: false,
  enabled: true,
  default_output: false,
  platform: '',
  has_snd_device: false,
  backends: {},
  configured_backend: 'auto',
  backend: '',
  device: 'default',
  devices: [],
})
const localAudioActive = ref(false)
const localAudioAvailable = computed(() =>
  Boolean(localAudioInfo.value.available && localAudioInfo.value.enabled)
)
// Home Assistant speaker power switch state (via /api/local-player/speaker).
const speakerConfigured = ref(false)
const speakerState = ref('unknown') // 'on' | 'off' | 'unavailable' | 'unknown'
const speakerName = ref('')
const speakerError = ref('')
const speakerBusy = ref(false)
// Server's configured max_track_duration_seconds (0 = unlimited, null = unknown yet).
const maxStreamSeconds = ref(null)

let audio = null
let shuffleOrder = []
let shufflePos = 0
let sleepTimer = null
let restoreTime = 0
let playbackAttempt = 0
let localVolumeTimer = null
let lastLocalVolumeSentAt = 0
let localVolumeThrottleAt = 0
let localStateBootstrapped = false
let keepAliveAudio = null
let silentWavUrl = ''
let lastPositionStateAt = 0

const LOCAL_VOLUME_THROTTLE_MS = 35

/**
 * Build a 10-second 8 kHz 16-bit mono WAV Blob URL carrying an inaudible
 * 20 Hz infrasonic sine wave at ~-63 dBFS (amplitude 32 / 32767).
 *
 * Why 10 s and -63 dBFS instead of 1 s of zeros:
 *  - Chromium ignores `<audio>` shorter than 5 s for Media Session
 *    (Android lockscreen & notification controls never appear).
 *  - Chromium's `AudioStreamMonitor` filters out streams below -72.25 dBFS
 *    as silent and suppresses the Android media notification.
 *  - 20 Hz at -63 dBFS is well above -72.25 dBFS yet far below phone
 *    speakers' physical frequency response (~200 Hz+), so it is completely
 *    inaudible while keeping Android/iOS lockscreen controls active.
 */
function getSilentWavUrl() {
  if (silentWavUrl) return silentWavUrl
  if (
    typeof Blob === 'undefined' ||
    typeof URL === 'undefined' ||
    typeof URL.createObjectURL !== 'function'
  ) {
    return ''
  }
  const sampleRate = 8000
  const durationSeconds = 10
  const numSamples = sampleRate * durationSeconds
  const dataSize = numSamples * 2 // 16-bit mono
  const buf = new ArrayBuffer(44 + dataSize)
  const view = new DataView(buf)
  const writeStr = (off, s) => {
    for (let i = 0; i < s.length; i++) view.setUint8(off + i, s.charCodeAt(i))
  }
  writeStr(0, 'RIFF')
  view.setUint32(4, 36 + dataSize, true)
  writeStr(8, 'WAVE')
  writeStr(12, 'fmt ')
  view.setUint32(16, 16, true) // PCM chunk size
  view.setUint16(20, 1, true) // PCM format
  view.setUint16(22, 1, true) // mono
  view.setUint32(24, sampleRate, true)
  view.setUint32(28, sampleRate * 2, true) // byte rate (sampleRate * 2 bytes)
  view.setUint16(32, 2, true) // block align
  view.setUint16(34, 16, true) // 16-bit signed PCM
  writeStr(36, 'data')
  view.setUint32(40, dataSize, true)
  const freq = 20
  const amp = 32 // ~-63 dBFS RMS, above Chromium's -72.25 dBFS silence gate
  const twoPiFOverFs = (2 * Math.PI * freq) / sampleRate
  for (let i = 0; i < numSamples; i++) {
    const sample = Math.round(Math.sin(twoPiFOverFs * i) * amp)
    view.setInt16(44 + i * 2, sample, true)
  }
  silentWavUrl = URL.createObjectURL(new Blob([buf], { type: 'audio/wav' }))
  return silentWavUrl
}

let keepAliveNeedsGesture = false

/**
 * Keep the OS Media Session (Android/iOS lockscreen & notification shade
 * controls) alive and responsive while audio plays on the remote Linux ALSA
 * speakers. Without an actively playing browser audio element (>= 5 s,
 * audible to Chromium's power monitor), mobile OSes suppress the media
 * notification and suspend the tab when the screen locks.
 */
function syncLocalKeepAlive(shouldRun = isLocalOutput() && isPlaying.value) {
  if (typeof Audio === 'undefined') return
  if (shouldRun) {
    if (!keepAliveAudio) {
      const url = getSilentWavUrl()
      if (!url) return
      keepAliveAudio = new Audio(url)
      keepAliveAudio.loop = true
      keepAliveAudio.volume = 1
      keepAliveAudio.addEventListener('playing', () => {
        keepAliveNeedsGesture = false
        updateMediaSession(currentTrack.value)
        updateMediaSessionPosition(true)
      })
      keepAliveAudio.addEventListener('loadedmetadata', () => {
        updateMediaSessionPosition(true)
      })
      keepAliveAudio.addEventListener('seeked', () => {
        updateMediaSessionPosition(true)
      })
    }
    if (keepAliveAudio.paused) {
      keepAliveAudio.play().then(
        () => {
          keepAliveNeedsGesture = false
          updateMediaSession(currentTrack.value)
          updateMediaSessionPosition(true)
        },
        () => {
          // Blocked by autoplay policy (e.g. opened page while server was
          // already playing): retry on the user's next tap anywhere.
          keepAliveNeedsGesture = true
        }
      )
    }
  } else {
    keepAliveNeedsGesture = false
    if (keepAliveAudio && !keepAliveAudio.paused) {
      keepAliveAudio.pause()
    }
  }
}

function sendLocalVolumeNow(payload) {
  lastLocalVolumeSentAt = Date.now()
  localVolumeThrottleAt = lastLocalVolumeSentAt
  if (
    typeof API?.sendLocalPlayerVolume === 'function' &&
    API.sendLocalPlayerVolume(payload)
  ) {
    return
  }
  if (typeof API?.localPlayerVolume === 'function') {
    void handleLocalApiResponse(API.localPlayerVolume(payload))
  }
}

function isLocalOutput() {
  return outputTarget.value === 'local'
}

function serializeTrackForServer(track) {
  if (!track) return null
  return {
    file: track.file || '',
    title: track.title || track.name || '',
    artist: track.artist || '',
    artists: Array.isArray(track.artists) ? track.artists : undefined,
    album: track.album || '',
    albumArtist: track.albumArtist || '',
    genre: track.genre || '',
    duration: Number(track.duration) || 0,
    cover: track.cover || '',
    hasCover: Boolean(track.hasCover),
    url: track.url || '',
    format: track.format || '',
    size: Number(track.size) || 0,
    explicit: Boolean(track.explicit),
    stream: Boolean(track.stream),
    video_id: track.video_id || '',
    isPodcast: Boolean(track.isPodcast),
    isPreview: Boolean(track.isPreview),
    podcastEpisodeId: track.podcastEpisodeId,
    isLiveStream: Boolean(track.isLiveStream),
  }
}

function applySpeakerState(data) {
  if (!data || typeof data !== 'object') return
  if (typeof data.configured === 'boolean') {
    speakerConfigured.value = data.configured
  }
  if (!speakerConfigured.value) {
    speakerState.value = 'unknown'
    speakerName.value = ''
    speakerError.value = ''
    return
  }
  if (typeof data.state === 'string' && data.state) {
    speakerState.value = data.state
  }
  if (typeof data.friendly_name === 'string') {
    speakerName.value = data.friendly_name
  }
  speakerError.value = data.error ? String(data.error) : ''
}

async function refreshSpeakerPower() {
  if (typeof API?.getSpeakerPower !== 'function') return null
  try {
    const res = await API.getSpeakerPower()
    const data = res?.data
    if (data) applySpeakerState(data)
    return data || null
  } catch {
    return null
  }
}

async function toggleSpeakerPower(action = 'toggle') {
  if (
    !speakerConfigured.value ||
    speakerBusy.value ||
    typeof API?.setSpeakerPower !== 'function'
  ) {
    return null
  }
  speakerBusy.value = true
  try {
    const res = await API.setSpeakerPower(action)
    const data = res?.data
    if (data) applySpeakerState(data)
    return data || null
  } catch (err) {
    const detail = err?.response?.data?.detail
    speakerError.value =
      typeof detail === 'string' && detail.trim() ? detail : 'unavailable'
    return null
  } finally {
    speakerBusy.value = false
  }
}

function applyLocalState(remote, { forceApply = false } = {}) {
  if (!remote || typeof remote !== 'object') return
  localAudioInfo.value = {
    ...localAudioInfo.value,
    available: Boolean(remote.available),
    enabled: remote.enabled !== false,
    default_output: Boolean(remote.default_output),
    platform: remote.platform ?? localAudioInfo.value.platform,
    has_snd_device: Boolean(
      remote.has_snd_device ?? localAudioInfo.value.has_snd_device
    ),
    backends: remote.backends || localAudioInfo.value.backends,
    configured_backend:
      remote.configured_backend || localAudioInfo.value.configured_backend,
    backend: remote.backend ?? localAudioInfo.value.backend,
    device: remote.device || localAudioInfo.value.device,
    devices: Array.isArray(remote.devices)
      ? remote.devices
      : localAudioInfo.value.devices,
  }
  localAudioActive.value = Boolean(
    remote.is_playing ||
    (Array.isArray(remote.playlist) && remote.playlist.length > 0)
  )
  if (typeof remote.speaker_configured === 'boolean') {
    const wasConfigured = speakerConfigured.value
    speakerConfigured.value = remote.speaker_configured
    if (!remote.speaker_configured) {
      speakerState.value = 'unknown'
      speakerName.value = ''
      speakerError.value = ''
    } else if (!wasConfigured || speakerState.value === 'unknown') {
      void refreshSpeakerPower()
    }
  }
  if (typeof remote.max_track_duration_seconds === 'number') {
    maxStreamSeconds.value = remote.max_track_duration_seconds
  }

  if (!localAudioAvailable.value && outputTarget.value === 'local') {
    outputTarget.value = 'browser'
    return
  }

  if (!forceApply && outputTarget.value !== 'local') return

  if (Array.isArray(remote.playlist)) {
    playlist.value = remote.playlist
  }
  if (typeof remote.current_index === 'number') {
    currentIndex.value = remote.current_index
  }
  isPlaying.value = Boolean(remote.is_playing)
  isBuffering.value = Boolean(remote.is_buffering)
  if (typeof remote.current_time === 'number') {
    currentTime.value = remote.current_time
  }
  if (typeof remote.duration === 'number') {
    duration.value = remote.duration
  }
  if (
    typeof remote.volume === 'number' &&
    Date.now() - lastLocalVolumeSentAt > 350
  ) {
    volume.value = remote.volume
    saveVolumeToStorage(LOCAL_VOLUME_KEY, remote.volume)
  }
  if (typeof remote.is_muted === 'boolean') {
    isMuted.value = remote.is_muted
  }
  if (typeof remote.playback_rate === 'number') {
    playbackRate.value = remote.playback_rate
  }
  if (remote.repeat_mode) {
    repeatMode.value = remote.repeat_mode
  }
  if (typeof remote.shuffle === 'boolean') {
    shuffle.value = remote.shuffle
  }
  if (remote.context !== undefined) {
    context.value = remote.context
  }
  playError.value = remote.error ? String(remote.error) : ''
}

function handleLocalApiResponse(promise) {
  return promise
    .then((res) => {
      if (res?.data) applyLocalState(res.data)
      return res?.data || null
    })
    .catch((err) => {
      isBuffering.value = false
      const detail = err?.response?.data?.detail
      playError.value =
        typeof detail === 'string' && detail.trim() ? detail : 'unplayable'
      return null
    })
}

async function refreshLocalAudio({ apply = false } = {}) {
  if (typeof API?.getLocalPlayerState !== 'function') return null
  try {
    const res = await API.getLocalPlayerState()
    const data = res?.data
    if (!data) return null
    if (!localStateBootstrapped) {
      localStateBootstrapped = true
      const savedOutput = storage()?.getItem(OUTPUT_KEY)
      const usable = Boolean(data.available && data.enabled !== false)
      if (
        usable &&
        (savedOutput === 'local' || (!savedOutput && data.default_output))
      ) {
        if (audio) audio.pause()
        outputTarget.value = 'local'
      }
    }
    applyLocalState(data, { forceApply: apply })
    return data
  } catch {
    return null
  }
}

async function setOutputTarget(target) {
  const next = target === 'local' ? 'local' : 'browser'
  if (next === outputTarget.value) return true
  if (next === 'local') {
    if (!localAudioAvailable.value) {
      await refreshLocalAudio()
      if (!localAudioAvailable.value) return false
    }
    const wasPlaying = isPlaying.value
    const tracks = playlist.value.slice()
    const idx = currentIndex.value
    const pos = currentTime.value
    const ctx = context.value
    if (audio) {
      audio.pause()
    }
    outputTarget.value = 'local'
    volume.value = readSavedVolume(LOCAL_VOLUME_KEY, volume.value)
    if (wasPlaying) syncLocalKeepAlive(true)
    try {
      storage()?.setItem(OUTPUT_KEY, 'local')
    } catch {
      // ignore
    }
    if (
      tracks.length > 0 &&
      idx >= 0 &&
      (wasPlaying || !localAudioActive.value)
    ) {
      await handleLocalApiResponse(
        API.localPlayerPlay({
          playlist: tracks.map(serializeTrackForServer),
          index: idx,
          position: pos,
          shuffle: shuffle.value,
          repeat: repeatMode.value,
          context: ctx,
          playback_rate: playbackRate.value,
          autoplay: wasPlaying,
        })
      )
    } else {
      await refreshLocalAudio({ apply: true })
    }
    return true
  }

  // Switching back from server speakers to this browser
  const wasPlaying = isPlaying.value
  const pos = currentTime.value
  const track = currentTrack.value
  outputTarget.value = 'browser'
  volume.value = defaultBrowserVolume()
  try {
    storage()?.setItem(OUTPUT_KEY, 'browser')
  } catch {
    // ignore
  }
  if (typeof API?.localPlayerPause === 'function') {
    API.localPlayerPause().catch(() => {})
  }
  if (track && track.url && typeof Audio !== 'undefined') {
    const a = ensureAudio()
    restoreTime = pos
    a.src = track.url
    a.volume = volume.value
    a.muted = isMuted.value
    a.playbackRate = playbackRate.value
    if (wasPlaying) {
      startPlayback(a)
    } else {
      isPlaying.value = false
    }
  } else {
    isPlaying.value = false
  }
  return true
}

function sendLocalQueueSync() {
  if (!isLocalOutput() || typeof API?.localPlayerQueue !== 'function') return
  void handleLocalApiResponse(
    API.localPlayerQueue({
      playlist: playlist.value.map(serializeTrackForServer),
      current_index: currentIndex.value,
      context: context.value,
    })
  )
}

async function playStreamUrl(
  url,
  { title = '', artist = '', cover = '' } = {}
) {
  const cleanUrl = String(url || '').trim()
  if (!cleanUrl) return false
  if (isLocalOutput()) {
    const data = await handleLocalApiResponse(
      API.localPlayerPlayUrl({ url: cleanUrl, title, artist, cover })
    )
    return Boolean(data && !data.error)
  }
  let fallbackTitle = title.trim()
  let fallbackArtist = artist.trim()
  try {
    const parsed = new URL(cleanUrl)
    if (!fallbackTitle) {
      fallbackTitle =
        parsed.pathname.split('/').filter(Boolean).pop() || parsed.host
    }
    if (!fallbackArtist) fallbackArtist = parsed.host
  } catch {
    if (!fallbackTitle) fallbackTitle = cleanUrl
  }
  playList(
    [
      {
        file: '',
        title: fallbackTitle,
        artist: fallbackArtist,
        album: '',
        albumArtist: '',
        duration: 0,
        cover,
        hasCover: Boolean(cover),
        url: cleanUrl,
        format: 'STREAM',
        size: 0,
        explicit: false,
        stream: false,
        isLiveStream: true,
      },
    ],
    { context: { type: 'stream', title: fallbackTitle, route: null } }
  )
  return true
}

function ensureAudio() {
  if (audio) return audio
  audio = new Audio()
  // Buffer aggressively: a stream starts while it is still arriving, and
  // the next one is already resolved one track ahead (see prefetchNext).
  audio.preload = 'auto'
  audio.volume = volume.value
  audio.playbackRate = playbackRate.value
  audio.addEventListener('timeupdate', () => {
    currentTime.value = audio.currentTime
  })
  audio.addEventListener('progress', () => {
    // The current track finished loading: warm the next one now, so a
    // skip starts instantly instead of waiting on the network.
    if (fullyBuffered()) maybePrefetch()
  })
  audio.addEventListener('loadedmetadata', () => {
    duration.value = isFinite(audio.duration) ? audio.duration : 0
    if (restoreTime) {
      audio.currentTime = Math.min(restoreTime, duration.value || 0)
      restoreTime = 0
    }
  })
  audio.addEventListener('durationchange', () => {
    duration.value = isFinite(audio.duration) ? audio.duration : 0
  })
  audio.addEventListener('ended', onEnded)
  audio.addEventListener('play', () => {
    isPlaying.value = true
  })
  audio.addEventListener('pause', () => {
    isPlaying.value = false
  })
  audio.addEventListener('waiting', () => {
    isBuffering.value = true
  })
  audio.addEventListener('playing', () => {
    isBuffering.value = false
    playError.value = ''
  })
  audio.addEventListener('error', () => {
    isBuffering.value = false
    playError.value = 'unplayable'
  })
  attachEqualizer(audio)
  return audio
}

function toTrack(item) {
  return typeof item === 'string' ? normalizeTrack(item) : item
}

// ── Shuffle order ────────────────────────────────────────────────────
function buildShuffleOrder() {
  const indices = playlist.value.map((_, i) => i)
  for (let i = indices.length - 1; i > 0; i--) {
    const j = Math.floor(Math.random() * (i + 1))
    ;[indices[i], indices[j]] = [indices[j], indices[i]]
  }
  // The playing track stays first so shuffling never skips it.
  const current = currentIndex.value
  if (current >= 0) {
    indices.splice(indices.indexOf(current), 1)
    indices.unshift(current)
  }
  shuffleOrder = indices
  shufflePos = 0
  shuffleVersion.value += 1
}

function trackIdentity(track) {
  return track?.file || track?.url || ''
}

function sameTrackOrder(a, b) {
  if (a.length !== b.length) return false
  // A streamed track has no file: its (fresh, expiring) URL identifies
  // it instead, so re-selecting the playing stream never restarts it by
  // accident - and a new stream never compares equal to the old one.
  return a.every((track, i) => trackIdentity(track) === trackIdentity(b[i]))
}

// ── Queue ────────────────────────────────────────────────────────────
function setPlaylist(files, options = {}) {
  const incoming = (files || []).map(toTrack)
  const tracks = incoming.filter((track) => !libraryOnly.value || !track.stream)
  if (libraryOnly.value && typeof options.startIndex === 'number') {
    const startIndex = tracks.indexOf(incoming[options.startIndex])
    if (startIndex < 0) return
    options = { ...options, startIndex }
  }
  if (options.context !== undefined) context.value = options.context
  if (
    typeof options.startIndex !== 'number' &&
    sameTrackOrder(tracks, playlist.value)
  ) {
    // Re-selecting the queue that's already loaded must not interrupt
    // what's currently playing.
    return
  }
  playlist.value = tracks
  if (typeof options.startIndex === 'number') {
    if (shuffle.value) {
      currentIndex.value = options.startIndex
      buildShuffleOrder()
    }
    playAt(options.startIndex)
    return
  }
  // Any other queue replacement drops whatever was playing/queued
  // before — a stale currentIndex would otherwise point at an unrelated
  // track in the new list that just happens to share the same position.
  currentIndex.value = -1
  pause()
  if (audio) {
    audio.removeAttribute('src')
  }
  currentTime.value = 0
  duration.value = 0
  if (shuffle.value) buildShuffleOrder()
  if (options.autoplay && tracks.length > 0) {
    playAt(shuffle.value ? shuffleOrder[0] : 0)
  }
}

/**
 * Load a queue and play it from `index`, `at` seconds into that song:
 * "Continue here" picking up what another device was playing.
 */
function resumeQueue(files, { index = 0, at = 0, context: ctx = null } = {}) {
  setPlaylist(files, { startIndex: index, context: ctx })
  if (currentIndex.value < 0) return
  restoreTime = Math.max(0, Number(at) || 0)
  currentTime.value = restoreTime
}

/** Play a list, optionally shuffled, starting from the first track. */
function playList(files, { context: ctx = null, shuffled = false } = {}) {
  const tracks = (files || [])
    .map(toTrack)
    .filter((track) => !libraryOnly.value || !track.stream)
  if (!tracks.length) return
  shuffle.value = shuffled
  playlist.value = tracks
  context.value = ctx
  currentIndex.value = -1
  if (shuffled) {
    buildShuffleOrder()
    playAt(shuffleOrder[0])
  } else {
    playAt(0)
  }
}

function insertTracks(files, position) {
  const tracks = (files || [])
    .map(toTrack)
    .filter((track) => !libraryOnly.value || !track.stream)
  if (!tracks.length) return
  if (!playlist.value.length) {
    setPlaylist(tracks, { autoplay: true, context: null })
    return
  }
  const list = playlist.value.slice()
  list.splice(position, 0, ...tracks)
  playlist.value = list
  // New rows may hold the next stream: let the loaded trigger below
  // reconsider what "one ahead" is.
  prefetchedFor = -1
  if (currentIndex.value >= position) currentIndex.value += tracks.length
  if (shuffle.value) {
    // Keep the shuffled path, slotting the new tracks in right after
    // the current one when asked to play them next.
    shuffleOrder = shuffleOrder.map((i) =>
      i >= position ? i + tracks.length : i
    )
    const added = tracks.map((_, k) => position + k)
    const at =
      position === currentIndex.value + 1 ? shufflePos + 1 : shuffleOrder.length
    shuffleOrder.splice(at, 0, ...added)
    shuffleVersion.value += 1
  }
  sendLocalQueueSync()
}

/** Add to the end of the queue. */
function enqueue(files) {
  insertTracks(files, playlist.value.length)
}

/** Add right after the current track. */
function playNext(files) {
  insertTracks(files, currentIndex.value + 1)
}

function moveTrack(from, to) {
  const list = playlist.value.slice()
  if (from === to || from < 0 || to < 0) return
  if (from >= list.length || to >= list.length) return
  const [track] = list.splice(from, 1)
  list.splice(to, 0, track)
  playlist.value = list
  const current = currentIndex.value
  if (current === from) currentIndex.value = to
  else if (from < current && to >= current) currentIndex.value = current - 1
  else if (from > current && to <= current) currentIndex.value = current + 1
  if (shuffle.value) buildShuffleOrder()
  sendLocalQueueSync()
}

function removeAt(index) {
  if (index < 0 || index >= playlist.value.length) return
  const list = playlist.value.slice()
  list.splice(index, 1)
  prefetchedFor = -1
  const wasCurrent = index === currentIndex.value
  playlist.value = list
  if (index < currentIndex.value) currentIndex.value -= 1
  if (shuffle.value) buildShuffleOrder()
  if (wasCurrent) {
    if (!list.length) {
      stop()
    } else {
      playAt(Math.min(index, list.length - 1))
    }
  } else {
    sendLocalQueueSync()
  }
}

/** Drop everything after the current track. */
function clearUpcoming() {
  if (currentIndex.value < 0) {
    stop()
    return
  }
  playlist.value = [playlist.value[currentIndex.value]]
  currentIndex.value = 0
  if (shuffle.value) buildShuffleOrder()
  sendLocalQueueSync()
}

/** Remove files that no longer exist (deleted from the library). */
function forgetFiles(files) {
  const gone = new Set(files)
  for (let i = playlist.value.length - 1; i >= 0; i--) {
    if (gone.has(playlist.value[i].file)) removeAt(i)
  }
}

/** Refresh queued track details (e.g. tags) from the library. */
function refreshTracks(byFile) {
  let changed = false
  const list = playlist.value.map((track) => {
    const fresh = byFile.get(track.file)
    if (fresh && fresh !== track) {
      changed = true
      return fresh
    }
    return track
  })
  if (changed) playlist.value = list
}

function stop() {
  if (isLocalOutput()) {
    playlist.value = []
    currentIndex.value = -1
    currentTime.value = 0
    duration.value = 0
    isPlaying.value = false
    isBuffering.value = false
    context.value = null
    if (typeof API?.localPlayerStop === 'function') {
      void handleLocalApiResponse(API.localPlayerStop())
    }
    return
  }
  pause()
  if (audio) audio.removeAttribute('src')
  playlist.value = []
  currentIndex.value = -1
  currentTime.value = 0
  restoreTime = 0
  duration.value = 0
  context.value = null
}

// ── Transport ────────────────────────────────────────────────────────
function playAt(index) {
  if (libraryOnly.value && playlist.value[index]?.stream) return
  if (index < 0 || index >= playlist.value.length) return
  const a = isLocalOutput() ? null : ensureAudio()
  currentIndex.value = index
  prefetchedFor = -1
  if (shuffle.value) {
    if (shuffleOrder.length !== playlist.value.length) buildShuffleOrder()
    const pos = shuffleOrder.indexOf(index)
    if (pos >= 0) shufflePos = pos
    shuffleVersion.value += 1
  }
  playError.value = ''
  if (needsStreamUrl(playlist.value[index])) {
    void playUnresolved(index)
    return
  }
  startAudio(a, index)
}

// Unresolved stream failures in a row before giving up on the queue
// (reset by any success) - a run of unresolvable tracks skips itself
// instead of stalling the player forever.
const MAX_RESOLVE_FAILURES = 3
let resolveFailures = 0

/** A streamed track whose fresh URL isn't known yet. */
function needsStreamUrl(track) {
  return !!track?.stream && !track.url
}

function startAudio(a, index) {
  if (libraryOnly.value && playlist.value[index]?.stream) return
  if (isLocalOutput()) {
    currentTime.value = 0
    isBuffering.value = true
    isPlaying.value = true
    syncLocalKeepAlive(true)
    if (typeof API?.localPlayerPlay === 'function') {
      void handleLocalApiResponse(
        API.localPlayerPlay({
          playlist: playlist.value.map(serializeTrackForServer),
          index,
          position: 0,
          shuffle: shuffle.value,
          repeat: repeatMode.value,
          context: context.value,
          playback_rate: playbackRate.value,
          autoplay: true,
        })
      )
    }
    maybePrefetch()
    return
  }
  a.src = playlist.value[index].url
  a.currentTime = 0
  a.volume = volume.value
  a.muted = isMuted.value
  // A track change doesn't reliably keep the rate in every browser — a
  // podcast episode played at 1.5x shouldn't drop back to 1x on next.
  a.playbackRate = playbackRate.value
  currentTime.value = 0
  startPlayback(a)
  // One track ahead: the next stream resolves while this one plays, so
  // advancing into it (or the track ending) never waits on the network.
  maybePrefetch()
}

// The next track is warmed once per current track: at its start, and
// again the moment it has fully loaded (whichever finds work first).
let prefetchedFor = -1

function maybePrefetch() {
  if (currentIndex.value < 0 || prefetchedFor === currentIndex.value) return
  prefetchedFor = currentIndex.value
  prefetchTrackNormalization(playlist.value[nextIndex()])
  prefetchNext()
}

/** True once the audio element holds the whole current track. */
function fullyBuffered() {
  const total = duration.value
  if (!(total > 0) || !audio) return false
  try {
    const buffered = audio.buffered
    for (let i = 0; i < buffered.length; i++) {
      if (buffered.end(i) >= total - 1) return true
    }
  } catch {
    return false
  }
  return false
}

/** Resolve an unstored stream track, then play it - or skip past it. */
async function playUnresolved(index) {
  const track = playlist.value[index]
  if (!isLocalOutput()) ensureAudio()
  resolving.value = track
  isBuffering.value = true
  playError.value = ''
  currentTime.value = 0
  duration.value = 0
  let url = ''
  let videoId = track?.video_id || ''
  try {
    ;({ url, videoId } = await resolveTrackUrl(track))
  } catch {
    url = ''
  } finally {
    if (resolving.value === track) resolving.value = null
  }
  // The queue moved on (or the track left it) while resolving.
  if (playlist.value[index] !== track || currentIndex.value !== index) return
  if (!url) {
    resolveFailures += 1
    if (resolveFailures >= MAX_RESOLVE_FAILURES) {
      resolveFailures = 0
      playError.value = 'unplayable'
      isBuffering.value = false
      pause()
      return
    }
    next()
    return
  }
  resolveFailures = 0
  playlist.value[index] = {
    ...track,
    url,
    ...(videoId ? { video_id: videoId } : {}),
  }
  startAudio(isLocalOutput() ? null : ensureAudio(), index)
}

/** Resolve the next unstored track while this one plays, one ahead. */
function prefetchNext() {
  if (libraryOnly.value) return
  const upcoming = nextIndex()
  if (upcoming < 0) return
  const track = playlist.value[upcoming]
  if (!needsStreamUrl(track)) return
  const list = playlist.value
  resolveTrackUrl(track).then(
    ({ url, videoId }) => {
      // Another queue took its place meanwhile: leave it alone.
      if (playlist.value === list && playlist.value[upcoming] === track) {
        playlist.value[upcoming] = { ...track, url }
      }
      // Warm the server download too for browser playback; local ALSA
      // streams directly on the fly without downloading the full file.
      if (!isLocalOutput()) warmServerCache(videoId)
    },
    () => {
      // Silent: advancing into it resolves again, with an error then.
    }
  )
}

function startPlayback(a) {
  if (libraryOnly.value && playlist.value[currentIndex.value]?.stream) return
  const attempt = ++playbackAttempt
  const track = playlist.value[currentIndex.value]
  const known = knownTrackNormalization(track)
  if (known === undefined) {
    // Normalized but not measured yet: hold the start until the server
    // answers (the request gives up quickly), so no moment of the song
    // plays at the wrong level.
    const identity = trackIdentity(track)
    const url = a.src
    a.pause()
    applyTrackNormalization(null)
    // Build/resume during the user gesture, before awaiting the measurement.
    resumeEqualizer()
    isBuffering.value = true
    void getTrackNormalization(track).then((profile) => {
      if (
        attempt !== playbackAttempt ||
        a.src !== url ||
        trackIdentity(playlist.value[currentIndex.value]) !== identity
      )
        return
      applyTrackNormalization(profile)
      isBuffering.value = false
      resumeEqualizer()
      a.play().catch(() => {})
    })
    return
  }
  applyTrackNormalization(known)
  resumeEqualizer()
  a.play().catch(() => {})
}

function play() {
  if (libraryOnly.value && playlist.value[currentIndex.value]?.stream) return
  if (playlist.value.length === 0) return
  if (isLocalOutput()) {
    if (currentIndex.value < 0) {
      playAt(shuffle.value && shuffleOrder.length ? shuffleOrder[0] : 0)
      return
    }
    if (needsStreamUrl(playlist.value[currentIndex.value])) {
      playAt(currentIndex.value)
      return
    }
    isPlaying.value = true
    syncLocalKeepAlive(true)
    if (typeof API?.localPlayerResume === 'function') {
      void handleLocalApiResponse(API.localPlayerResume())
    }
    return
  }
  const a = ensureAudio()
  if (currentIndex.value < 0) {
    playAt(shuffle.value && shuffleOrder.length ? shuffleOrder[0] : 0)
    return
  }
  if (!a.src) {
    // Paused mid-resolve (or before it started): go through playAt so an
    // unstored track resolves instead of loading an empty src.
    if (needsStreamUrl(playlist.value[currentIndex.value])) {
      playAt(currentIndex.value)
      return
    }
    a.src = playlist.value[currentIndex.value].url
  }
  startPlayback(a)
}

function pause() {
  playbackAttempt += 1
  isBuffering.value = false
  if (isLocalOutput()) {
    isPlaying.value = false
    if (typeof API?.localPlayerPause === 'function') {
      void handleLocalApiResponse(API.localPlayerPause())
    }
    return
  }
  if (audio) audio.pause()
}

function toggle() {
  if (isPlaying.value) pause()
  else play()
}

function seek(seconds) {
  const max = duration.value > 0 ? duration.value : Infinity
  const clamped = Math.max(0, Math.min(max, Number(seconds) || 0))
  if (isLocalOutput()) {
    currentTime.value = clamped
    updateMediaSessionPosition(true)
    if (typeof API?.localPlayerSeek === 'function') {
      void handleLocalApiResponse(API.localPlayerSeek(clamped))
    }
    return
  }
  const a = ensureAudio()
  a.currentTime = clamped
  currentTime.value = clamped
  updateMediaSessionPosition(true)
}

function seekRatio(ratio) {
  if (!duration.value) return
  seek(duration.value * Math.max(0, Math.min(1, ratio)))
}

function seekBy(delta) {
  seek(currentTime.value + delta)
}

function setVolume(v, { immediate = false } = {}) {
  const clamped = Math.max(0, Math.min(1, v))
  volume.value = clamped
  if (clamped > 0 && isMuted.value) {
    isMuted.value = false
    if (audio) audio.muted = false
  }
  if (isLocalOutput()) {
    saveVolumeToStorage(LOCAL_VOLUME_KEY, clamped)
    const now = Date.now()
    lastLocalVolumeSentAt = now
    const payload = { volume: volume.value, muted: isMuted.value }
    if (immediate || now - localVolumeThrottleAt >= LOCAL_VOLUME_THROTTLE_MS) {
      if (localVolumeTimer) {
        clearTimeout(localVolumeTimer)
        localVolumeTimer = null
      }
      sendLocalVolumeNow(payload)
    } else if (!localVolumeTimer) {
      const wait = LOCAL_VOLUME_THROTTLE_MS - (now - localVolumeThrottleAt)
      localVolumeTimer = setTimeout(() => {
        localVolumeTimer = null
        sendLocalVolumeNow({ volume: volume.value, muted: isMuted.value })
      }, wait)
    }
    return
  }
  if (audio) audio.volume = clamped
  saveVolumeToStorage(VOLUME_KEY, clamped)
}

function toggleMute() {
  isMuted.value = !isMuted.value
  if (isLocalOutput()) {
    if (localVolumeTimer) {
      clearTimeout(localVolumeTimer)
      localVolumeTimer = null
    }
    sendLocalVolumeNow({ volume: volume.value, muted: isMuted.value })
    return
  }
  if (audio) audio.muted = isMuted.value
}

function setPlaybackRate(rate) {
  const clamped = Math.max(0.5, Math.min(3, rate))
  playbackRate.value = clamped
  if (isLocalOutput()) {
    if (typeof API?.localPlayerRate === 'function') {
      void handleLocalApiResponse(API.localPlayerRate(clamped))
    }
    return
  }
  if (audio) audio.playbackRate = clamped
  try {
    storage()?.setItem(RATE_KEY, String(clamped))
  } catch {
    // ignore
  }
}

function nextIndex() {
  if (playlist.value.length === 0) return -1
  if (shuffle.value) {
    if (shuffleOrder.length !== playlist.value.length) buildShuffleOrder()
    const nextPos = shufflePos + 1
    if (nextPos >= shuffleOrder.length) {
      return repeatMode.value === 'all' ? shuffleOrder[0] : -1
    }
    return shuffleOrder[nextPos]
  }
  const i = currentIndex.value + 1
  if (i >= playlist.value.length) {
    return repeatMode.value === 'all' ? 0 : -1
  }
  return i
}

function prevIndex() {
  if (playlist.value.length === 0) return -1
  if (shuffle.value) {
    if (shuffleOrder.length !== playlist.value.length) buildShuffleOrder()
    const prevPos = (shufflePos - 1 + shuffleOrder.length) % shuffleOrder.length
    return shuffleOrder[prevPos]
  }
  const i = currentIndex.value - 1
  if (i < 0) {
    return repeatMode.value === 'all' ? playlist.value.length - 1 : 0
  }
  return i
}

function next() {
  if (isLocalOutput()) {
    if (typeof API?.localPlayerNext === 'function') {
      void handleLocalApiResponse(API.localPlayerNext())
    }
    return
  }
  const i = nextIndex()
  if (i < 0) {
    pause()
    return
  }
  playAt(i)
}

function prev() {
  if (isLocalOutput()) {
    if (typeof API?.localPlayerPrev === 'function') {
      void handleLocalApiResponse(API.localPlayerPrev())
    }
    return
  }
  const a = ensureAudio()
  if (a.currentTime > 3) {
    seek(0)
    return
  }
  const i = prevIndex()
  if (i < 0) return
  playAt(i)
}

function onEnded() {
  if (sleepAt.value === 'track') {
    setSleepTimer(null)
    pause()
    return
  }
  if (repeatMode.value === 'one') {
    seek(0)
    if (audio) startPlayback(audio)
    return
  }
  next()
}

function setRepeat(mode) {
  if (!['off', 'all', 'one'].includes(mode)) return
  repeatMode.value = mode
  if (isLocalOutput() && typeof API?.localPlayerMode === 'function') {
    void handleLocalApiResponse(API.localPlayerMode({ repeat: mode }))
  }
}

function cycleRepeat() {
  const order = ['off', 'all', 'one']
  const i = order.indexOf(repeatMode.value)
  setRepeat(order[(i + 1) % order.length])
}

function setShuffle(v) {
  shuffle.value = !!v
  if (shuffle.value) buildShuffleOrder()
  if (isLocalOutput() && typeof API?.localPlayerMode === 'function') {
    void handleLocalApiResponse(API.localPlayerMode({ shuffle: shuffle.value }))
  }
}

function toggleShuffle() {
  setShuffle(!shuffle.value)
}

// ── Sleep timer ──────────────────────────────────────────────────────
/** `minutes` (number), `'track'` (end of this track) or null (off). */
function setSleepTimer(minutes) {
  if (sleepTimer) {
    clearTimeout(sleepTimer)
    sleepTimer = null
  }
  if (minutes === 'track') {
    sleepAt.value = 'track'
    return
  }
  if (!minutes) {
    sleepAt.value = null
    return
  }
  sleepAt.value = Date.now() + minutes * 60 * 1000
  sleepTimer = setTimeout(
    () => {
      pause()
      sleepAt.value = null
      sleepTimer = null
    },
    minutes * 60 * 1000
  )
}

// ── Derived state ────────────────────────────────────────────────────
const currentTrack = computed(() =>
  currentIndex.value >= 0 && currentIndex.value < playlist.value.length
    ? playlist.value[currentIndex.value]
    : null
)

const progressPct = computed(() =>
  duration.value > 0 ? (currentTime.value / duration.value) * 100 : 0
)

/** Upcoming tracks, in the order they'll play: `[{ track, index }]`. */
const upcoming = computed(() => {
  const list = playlist.value
  // Reading these keeps the computed in step with shuffle/index changes.
  const current = currentIndex.value
  shuffleVersion.value
  if (shuffle.value && shuffleOrder.length === list.length) {
    return shuffleOrder
      .slice(shufflePos + 1)
      .map((index) => ({ track: list[index], index }))
  }
  return list
    .slice(current + 1)
    .map((track, k) => ({ track, index: current + 1 + k }))
})

// ── Media Session (lock screen / headset / keyboard media keys) ──────
function updateMediaSessionPosition(force = false) {
  if (
    typeof navigator === 'undefined' ||
    !('mediaSession' in navigator) ||
    typeof navigator.mediaSession.setPositionState !== 'function'
  ) {
    return
  }
  const now = Date.now()
  if (!force && now - lastPositionStateAt < 1000) return
  lastPositionStateAt = now
  const dur = Number(duration.value)
  if (!Number.isFinite(dur) || dur <= 0) {
    try {
      navigator.mediaSession.setPositionState(null)
    } catch {
      // ignore
    }
    return
  }
  const pos = Math.max(0, Math.min(dur, Number(currentTime.value) || 0))
  const rate = Math.max(0.5, Math.min(3, Number(playbackRate.value) || 1))
  try {
    navigator.mediaSession.setPositionState({
      duration: dur,
      playbackRate: isPlaying.value ? rate : 0,
      position: pos,
    })
  } catch {
    try {
      navigator.mediaSession.setPositionState({
        duration: dur,
        playbackRate: rate,
        position: pos,
      })
    } catch {
      // Unsupported position state on this browser.
    }
  }
}

function updateMediaSession(track) {
  if (typeof navigator === 'undefined' || !('mediaSession' in navigator)) {
    return
  }
  const session = navigator.mediaSession
  if (!track) {
    session.metadata = null
    updateMediaSessionPosition(true)
    return
  }
  if (typeof MediaMetadata !== 'undefined') {
    const origin = typeof location !== 'undefined' ? location.origin : ''
    const cover = String(track.cover || '')
    const artwork =
      track.hasCover && cover
        ? [
            {
              src: cover.startsWith('http') ? cover : `${origin}${cover}`,
              sizes: '512x512',
            },
          ]
        : []
    session.metadata = new MediaMetadata({
      title: track.title,
      artist: track.artist,
      album: track.album || '',
      artwork,
    })
  }
  const handlers = {
    play: () => play(),
    pause: () => pause(),
    previoustrack: () => prev(),
    nexttrack: () => next(),
    seekbackward: (details) => seekBy(-(details?.seekOffset || 10)),
    seekforward: (details) => seekBy(details?.seekOffset || 10),
    seekto: (details) => {
      if (typeof details?.seekTime === 'number') seek(details.seekTime)
    },
    stop: () => pause(),
  }
  for (const [action, handler] of Object.entries(handlers)) {
    try {
      session.setActionHandler(action, handler)
    } catch {
      // Unsupported action on this browser.
    }
  }
  updateMediaSessionPosition(true)
}

watch(currentTrack, (track) => updateMediaSession(track), { immediate: true })

// Switched on mid-song: level the current one too (the equalizer ramps
// to it), instead of waiting for the next.
watch(normalizationEnabled, (on) => {
  const track = playlist.value[currentIndex.value]
  if (!on || !track?.file) return
  void getTrackNormalization(track).then((profile) => {
    if (
      normalizationEnabled.value &&
      playlist.value[currentIndex.value] === track
    )
      applyTrackNormalization(profile)
  })
})
watch(libraryOnly, (enabled) => {
  if (!enabled) return
  const selected = playlist.value[currentIndex.value]
  if (selected?.stream) {
    pause()
    if (audio) {
      audio.removeAttribute('src')
      audio.load()
    }
    isBuffering.value = false
    resolving.value = null
  }
  playlist.value = playlist.value.filter((track) => !track.stream)
  currentIndex.value = playlist.value.indexOf(selected)
  if (shuffle.value) buildShuffleOrder()
})
watch([isPlaying, outputTarget], ([playing]) => {
  syncLocalKeepAlive()
  if (typeof navigator !== 'undefined' && 'mediaSession' in navigator) {
    navigator.mediaSession.playbackState = playing ? 'playing' : 'paused'
  }
  updateMediaSessionPosition(true)
})
watch([duration, playbackRate], () => updateMediaSessionPosition(true))
watch(currentTime, () => updateMediaSessionPosition(false))

// ── Persist the session across reloads ───────────────────────────────
function saveSession() {
  const store = storage()
  if (!store) return
  // A stream's URL expires within hours: persisting it would restore a
  // dead track, so a queue holding one is never saved at all.
  if (
    !playlist.value.length ||
    playlist.value.length > MAX_PERSISTED_TRACKS ||
    playlist.value.some((track) => track?.stream)
  ) {
    store.removeItem(SESSION_KEY)
    return
  }
  try {
    store.setItem(
      SESSION_KEY,
      JSON.stringify({
        tracks: playlist.value,
        index: currentIndex.value,
        time: Math.floor(currentTime.value),
        context: context.value,
        shuffle: shuffle.value,
        repeat: repeatMode.value,
      })
    )
  } catch {
    // Quota exceeded — keep playing, just don't persist.
  }
}

function restoreSession() {
  const raw = storage()?.getItem(SESSION_KEY)
  if (!raw) return
  try {
    const saved = JSON.parse(raw)
    if (!Array.isArray(saved.tracks) || !saved.tracks.length) return
    playlist.value = saved.tracks
    currentIndex.value = Math.min(saved.index ?? -1, saved.tracks.length - 1)
    context.value = saved.context || null
    repeatMode.value = saved.repeat || 'off'
    shuffle.value = !!saved.shuffle
    if (shuffle.value) buildShuffleOrder()
    const track = currentTrack.value
    if (track) {
      const a = ensureAudio()
      restoreTime = saved.time || 0
      currentTime.value = restoreTime
      a.src = track.url
    }
  } catch {
    storage()?.removeItem(SESSION_KEY)
  }
}

if (typeof window !== 'undefined' && typeof Audio !== 'undefined') {
  restoreSession()
  watch([playlist, currentIndex, context, shuffle, repeatMode], () => {
    if (!isLocalOutput()) saveSession()
  })
  window.addEventListener('pagehide', () => {
    if (!isLocalOutput()) saveSession()
  })
  if (typeof document !== 'undefined') {
    document.addEventListener('visibilitychange', () => {
      if (!document.hidden) {
        if (isLocalOutput()) void refreshLocalAudio({ apply: true })
        if (speakerConfigured.value) void refreshSpeakerPower()
      }
    })
  }
  window.addEventListener(
    'pointerdown',
    () => {
      if (keepAliveNeedsGesture && isLocalOutput() && isPlaying.value) {
        syncLocalKeepAlive(true)
      }
    },
    { passive: true }
  )
  setInterval(() => {
    if (isPlaying.value && !isLocalOutput()) saveSession()
  }, 5000)
  if (typeof API?.onMessage === 'function') {
    API.onMessage((msg) => {
      if (msg?.type === 'local_player_state') {
        applyLocalState(msg.state)
      } else if (msg?.type === 'local_player_speaker') {
        applySpeakerState(msg.speaker)
      }
    })
  }
  void refreshLocalAudio()
}

// ── Public API ───────────────────────────────────────────────────────
export function formatTime(seconds) {
  if (!isFinite(seconds) || seconds < 0) return '0:00'
  const total = Math.floor(seconds)
  const m = Math.floor(total / 60)
  const s = total % 60
  return `${m}:${s.toString().padStart(2, '0')}`
}

export function trackInfoFromFile(file) {
  return normalizeTrack(file)
}

export function usePlayer() {
  return {
    playlist,
    currentIndex,
    currentTrack,
    upcoming,
    context,
    isPlaying,
    isBuffering,
    playError,
    currentTime,
    duration,
    progressPct,
    volume,
    isMuted,
    playbackRate,
    repeatMode,
    shuffle,
    sleepAt,
    resolving,
    outputTarget,
    localAudioAvailable,
    localAudioInfo,
    localAudioActive,
    speakerConfigured,
    speakerState,
    speakerName,
    speakerError,
    speakerBusy,
    maxStreamSeconds,
    setOutputTarget,
    refreshLocalAudio,
    refreshSpeakerPower,
    toggleSpeakerPower,
    playStreamUrl,
    setPlaylist,
    resumeQueue,
    playList,
    enqueue,
    playNext,
    moveTrack,
    removeAt,
    clearUpcoming,
    forgetFiles,
    refreshTracks,
    stop,
    playAt,
    play,
    pause,
    toggle,
    seek,
    seekRatio,
    seekBy,
    setVolume,
    toggleMute,
    setPlaybackRate,
    next,
    prev,
    setRepeat,
    cycleRepeat,
    setShuffle,
    toggleShuffle,
    setSleepTimer,
  }
}
