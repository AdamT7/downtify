import { beforeEach, describe, expect, it, vi } from 'vitest'

describe('player local Linux audio output integration', () => {
  beforeEach(() => {
    vi.resetModules()
    const store = new Map()
    globalThis.window = {
      innerWidth: 1280,
      location: { protocol: 'http:', hostname: 'localhost', port: '' },
      addEventListener: vi.fn(),
    }
    globalThis.localStorage = {
      getItem: (k) => (store.has(k) ? store.get(k) : null),
      setItem: (k, v) => store.set(k, String(v)),
      removeItem: (k) => store.delete(k),
    }
  })

  it('switches to server output and forwards playback commands to API', async () => {
    const wsHandlers = []
    const localPlayerPlay = vi.fn().mockResolvedValue({
      data: {
        available: true,
        enabled: true,
        backend: 'mpg123',
        device: 'default',
        is_playing: true,
        is_buffering: false,
        current_time: 0,
        duration: 180,
        volume: 0.85,
        is_muted: false,
        playback_rate: 1,
        repeat_mode: 'off',
        shuffle: false,
        current_index: 0,
        playlist: [
          {
            file: 'Artist - Song.mp3',
            title: 'Song',
            artist: 'Artist',
            url: '/downloads/Artist%20-%20Song.mp3',
            duration: 180,
          },
        ],
        context: null,
        error: '',
      },
    })
    const localPlayerPlayUrl = vi.fn().mockResolvedValue({
      data: {
        available: true,
        enabled: true,
        backend: 'mpg123',
        device: 'default',
        is_playing: true,
        is_buffering: false,
        current_time: 0,
        duration: 0,
        volume: 0.85,
        is_muted: false,
        playback_rate: 1,
        repeat_mode: 'off',
        shuffle: false,
        current_index: 0,
        playlist: [
          {
            file: '',
            title: 'groovesalad-128-mp3',
            artist: 'ice1.somafm.com',
            url: 'http://ice1.somafm.com/groovesalad-128-mp3',
            isLiveStream: true,
          },
        ],
        context: null,
        error: '',
      },
    })
    const localPlayerPause = vi.fn().mockResolvedValue({
      data: { available: true, enabled: true, is_playing: false },
    })
    const localPlayerNext = vi.fn().mockResolvedValue({
      data: {
        available: true,
        enabled: true,
        is_playing: true,
        current_index: 1,
      },
    })
    const localPlayerSeek = vi.fn().mockResolvedValue({
      data: {
        available: true,
        enabled: true,
        is_playing: true,
        current_time: 30,
      },
    })
    const sendLocalPlayerVolume = vi.fn().mockReturnValue(true)
    const mediaHandlers = {}
    const setPositionState = vi.fn()
    vi.stubGlobal('navigator', {
      mediaSession: {
        metadata: null,
        playbackState: 'none',
        setActionHandler: (action, fn) => {
          mediaHandlers[action] = fn
        },
        setPositionState,
      },
    })

    vi.doMock('/src/model/api', () => ({
      default: {
        onMessage: (fn) => {
          wsHandlers.push(fn)
          return () => {}
        },
        getLocalPlayerState: vi.fn().mockResolvedValue({
          data: {
            available: true,
            enabled: true,
            default_output: false,
            backend: 'mpg123',
            device: 'default',
            devices: [{ id: 'default', label: 'default' }],
            is_playing: false,
            playlist: [],
            current_index: -1,
          },
        }),
        localPlayerPlay,
        localPlayerPlayUrl,
        localPlayerPause,
        localPlayerResume: vi.fn().mockResolvedValue({ data: {} }),
        localPlayerStop: vi.fn().mockResolvedValue({ data: {} }),
        localPlayerNext,
        localPlayerPrev: vi.fn().mockResolvedValue({ data: {} }),
        localPlayerSeek,
        localPlayerVolume: vi.fn().mockResolvedValue({ data: {} }),
        sendLocalPlayerVolume,
        localPlayerRate: vi.fn().mockResolvedValue({ data: {} }),
        localPlayerMode: vi.fn().mockResolvedValue({ data: {} }),
        localPlayerQueue: vi.fn().mockResolvedValue({ data: {} }),
        prefetchStream: vi.fn().mockResolvedValue({ data: {} }),
      },
    }))

    const { usePlayer } = await import('../model/player.js')
    const player = usePlayer()

    await player.refreshLocalAudio()
    expect(player.localAudioAvailable.value).toBe(true)
    expect(player.outputTarget.value).toBe('browser')

    const switched = await player.setOutputTarget('local')
    expect(switched).toBe(true)
    expect(player.outputTarget.value).toBe('local')

    player.playList(['Artist - Song.mp3'])
    await Promise.resolve()
    expect(localPlayerPlay).toHaveBeenCalledTimes(1)
    expect(localPlayerPlay.mock.calls[0][0].playlist[0].file).toBe(
      'Artist - Song.mp3'
    )
    expect(localPlayerPlay.mock.calls[0][0].volume).toBeUndefined()

    player.pause()
    expect(localPlayerPause).toHaveBeenCalledTimes(1)

    player.seek(30)
    expect(localPlayerSeek).toHaveBeenCalledWith(30)

    player.next()
    expect(localPlayerNext).toHaveBeenCalledTimes(1)

    // Fast WebSocket volume path fires immediately on first move and persists
    player.setVolume(0.42)
    expect(sendLocalPlayerVolume).toHaveBeenCalledWith({
      volume: 0.42,
      muted: false,
    })
    expect(
      globalThis.localStorage.getItem('downtify-local-player-volume')
    ).toBe('0.42')

    // OS lockscreen / notification media session handlers route to local server
    mediaHandlers.seekto?.({ seekTime: 45 })
    expect(localPlayerSeek).toHaveBeenCalledWith(45)
    mediaHandlers.nexttrack?.()
    expect(localPlayerNext).toHaveBeenCalledTimes(2)
    expect(setPositionState).toHaveBeenCalled()

    const streamOk = await player.playStreamUrl(
      'http://ice1.somafm.com/groovesalad-128-mp3'
    )
    expect(streamOk).toBe(true)
    expect(localPlayerPlayUrl).toHaveBeenCalledWith({
      url: 'http://ice1.somafm.com/groovesalad-128-mp3',
      title: '',
      artist: '',
      cover: '',
    })
  })

  it('tracks Home Assistant speaker power state and syncs over WebSocket', async () => {
    const wsHandlers = []
    const getSpeakerPower = vi.fn().mockResolvedValue({
      data: {
        configured: true,
        state: 'off',
        entity_id: 'switch.speakers',
        friendly_name: 'Desk Speakers',
        error: '',
      },
    })
    const setSpeakerPower = vi.fn().mockResolvedValue({
      data: {
        configured: true,
        state: 'on',
        entity_id: 'switch.speakers',
        friendly_name: 'Desk Speakers',
        error: '',
      },
    })

    vi.stubGlobal(
      'Audio',
      class {
        addEventListener() {}
        pause() {}
        play() {
          return Promise.resolve()
        }
        removeAttribute() {}
        load() {}
      }
    )

    vi.doMock('/src/model/api', () => ({
      default: {
        onMessage: (fn) => {
          wsHandlers.push(fn)
          return () => {}
        },
        getLocalPlayerState: vi.fn().mockResolvedValue({
          data: {
            available: true,
            enabled: true,
            default_output: false,
            speaker_configured: true,
            backend: 'aplay',
            device: 'default',
            devices: [],
            is_playing: false,
            playlist: [],
            current_index: -1,
          },
        }),
        getSpeakerPower,
        setSpeakerPower,
      },
    }))

    const { usePlayer } = await import('../model/player.js')
    const player = usePlayer()

    await player.refreshLocalAudio()
    await Promise.resolve()
    expect(player.speakerConfigured.value).toBe(true)
    expect(getSpeakerPower).toHaveBeenCalled()
    expect(player.speakerState.value).toBe('off')
    expect(player.speakerName.value).toBe('Desk Speakers')

    await player.toggleSpeakerPower()
    expect(setSpeakerPower).toHaveBeenCalledWith('toggle')
    expect(player.speakerState.value).toBe('on')

    // Another client toggles the speaker off over WebSocket
    wsHandlers.forEach((fn) =>
      fn({
        type: 'local_player_speaker',
        speaker: {
          configured: true,
          state: 'off',
          entity_id: 'switch.speakers',
          friendly_name: 'Desk Speakers',
          error: '',
        },
      })
    )
    expect(player.speakerState.value).toBe('off')
  })
})
