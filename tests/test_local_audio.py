"""Tests for server-side Linux ALSA local audio playback."""

from __future__ import annotations

import asyncio
from array import array
from pathlib import Path
from typing import Any, Optional

import pytest
from fastapi.testclient import TestClient

from downtify.core import paths
from downtify.player import ha_speaker, local_audio
from downtify.player.local_audio import (
    AplayRunner,
    BaseRunner,
    LocalAudioPlayer,
    Mpg123Runner,
    MpvRunner,
    effective_local_audio_settings,
    normalize_local_audio_settings,
    parse_aplay_list_output,
    parse_proc_asound_pcm,
    resolve_backend_name,
    sanitize_backend,
    sanitize_device,
    scale_pcm_s16le,
    validate_stream_url,
)
from downtify.services.state import state
from downtify.web.app import build_app


class _FakeRunner(BaseRunner):
    """In-memory runner recording all transport commands for tests."""

    def __init__(self, backend_name: str, **callbacks: Any) -> None:
        super().__init__(**callbacks)
        self.backend_name = backend_name
        self.started_with: Optional[dict[str, Any]] = None
        self.volume_calls: list[tuple[float, bool]] = []
        self.seek_calls: list[float] = []
        self.rate_calls: list[float] = []
        self.paused = False
        self.stopped = False
        self.support_live_pause = True
        self.support_live_volume = True
        self.support_live_seek = True
        self.support_live_rate = True

    def start(self, target: str, **kwargs: Any) -> None:
        self.started_with = {'target': target, **kwargs}
        self._on_playing()

    def set_volume(self, volume: float, muted: bool) -> bool:
        self.volume_calls.append((volume, muted))
        return self.support_live_volume

    def pause(self) -> bool:
        self.paused = True
        return self.support_live_pause

    def resume(self) -> bool:
        self.paused = False
        return self.support_live_pause

    def seek(self, seconds: float) -> bool:
        self.seek_calls.append(seconds)
        return self.support_live_seek

    def set_rate(self, rate: float) -> bool:
        self.rate_calls.append(rate)
        return self.support_live_rate

    def stop(self) -> None:
        super().stop()
        self.stopped = True

    def trigger_eof(self) -> None:
        self._on_eof()


# ── Pure helpers ─────────────────────────────────────────────────────────


def test_sanitize_device_and_backend():
    assert sanitize_device('default') == 'default'
    assert sanitize_device('plughw:0,0') == 'plughw:0,0'
    assert sanitize_device('sysdefault:CARD=Headphones') == (
        'sysdefault:CARD=Headphones'
    )
    assert sanitize_device('-o') == 'default'
    assert sanitize_device('bad; rm -rf /') == 'default'
    assert sanitize_device('') == 'default'

    assert sanitize_backend('mpg123') == 'mpg123'
    assert sanitize_backend('APLAY') == 'aplay'
    assert sanitize_backend('mpv') == 'mpv'
    assert sanitize_backend('unknown') == 'auto'


def test_validate_stream_url_accepts_somafm_and_rejects_unsafe():
    url = 'http://ice1.somafm.com/groovesalad-128-mp3'
    assert validate_stream_url(url) == url
    assert (
        validate_stream_url('https://stream.example.org/radio.mp3')
        == 'https://stream.example.org/radio.mp3'
    )
    for bad in (
        '',
        'file:///etc/passwd',
        '/etc/passwd',
        '-o alsa',
        'ftp://example.com/a.mp3',
        'http://example.com/a\nQUIT',
    ):
        with pytest.raises(
            ValueError,
            match='empty|invalid|http:// and https://',
        ):
            validate_stream_url(bad)


def test_scale_pcm_s16le():
    raw = array('h', [1000, -2000, 32767, -32768]).tobytes()
    assert scale_pcm_s16le(raw, 1.0) == raw
    assert scale_pcm_s16le(raw, 0.0) == b'\x00' * len(raw)

    half = array('h')
    half.frombytes(scale_pcm_s16le(raw, 0.5))
    assert list(half) == [500, -1000, 16383, -16384]


def test_parse_alsa_device_outputs():
    aplay_out = (
        'null\n'
        '    Discard all samples\n'
        'default\n'
        '    Playback/recording through the PulseAudio sound server\n'
        'plughw:CARD=Headphones,DEV=0\n'
        '    bcm2835 Headphones, bcm2835 Headphones\n'
        '    Hardware device with all software conversions\n'
    )
    devices = parse_aplay_list_output(aplay_out)
    ids = [d['id'] for d in devices]
    assert 'null' not in ids
    assert ids == ['default', 'plughw:CARD=Headphones,DEV=0']
    assert 'bcm2835 Headphones' in devices[1]['label']

    proc_pcm = (
        '00-00: bcm2835 Headphones : bcm2835 Headphones : playback 8\n'
        '01-00: USB Audio : USB Audio : capture 1\n'
        '02-00: HDMI 0 : HDMI 0 : playback 1\n'
    )
    proc_devs = parse_proc_asound_pcm(proc_pcm)
    assert [d['id'] for d in proc_devs] == ['plughw:0,0', 'plughw:2,0']


def test_resolve_backend_name_priority():
    assert (
        resolve_backend_name(
            'auto',
            {
                'mpv': '/usr/bin/mpv',
                'aplay': '/usr/bin/aplay',
                'ffmpeg': '/usr/bin/ffmpeg',
                'mpg123': '/usr/bin/mpg123',
            },
        )
        == 'mpv'
    )
    assert (
        resolve_backend_name(
            'auto',
            {
                'mpv': None,
                'aplay': '/usr/bin/aplay',
                'ffmpeg': '/usr/bin/ffmpeg',
                'mpg123': '/usr/bin/mpg123',
            },
        )
        == 'aplay'
    )
    assert (
        resolve_backend_name(
            'auto',
            {
                'mpv': None,
                'aplay': None,
                'ffmpeg': None,
                'mpg123': '/usr/bin/mpg123',
            },
        )
        == 'mpg123'
    )
    assert (
        resolve_backend_name(
            'mpg123',
            {
                'mpv': '/usr/bin/mpv',
                'aplay': '/usr/bin/aplay',
                'ffmpeg': '/usr/bin/ffmpeg',
                'mpg123': '/usr/bin/mpg123',
            },
        )
        == 'mpg123'
    )
    assert (
        resolve_backend_name(
            'aplay',
            {
                'mpv': None,
                'aplay': '/usr/bin/aplay',
                'ffmpeg': None,
                'mpg123': None,
            },
        )
        is None
    )


def test_effective_local_audio_settings_env_overrides(monkeypatch):
    base = normalize_local_audio_settings({
        'enabled': False,
        'default_output': False,
        'backend': 'aplay',
        'device': 'default',
    })
    assert base == {
        'enabled': False,
        'default_output': False,
        'backend': 'aplay',
        'device': 'default',
        'ha_url': '',
        'ha_token': '',
        'ha_entity_id': '',
        'ha_auto_power_on': False,
    }
    monkeypatch.setenv('DOWNTIFY_LOCAL_AUDIO', 'true')
    monkeypatch.setenv('DOWNTIFY_LOCAL_AUDIO_DEFAULT', '1')
    monkeypatch.setenv('DOWNTIFY_LOCAL_AUDIO_BACKEND', 'mpg123')
    monkeypatch.setenv('DOWNTIFY_LOCAL_AUDIO_DEVICE', 'plughw:1,0')
    monkeypatch.setenv('DOWNTIFY_HA_URL', 'http://192.168.1.50:8123')
    monkeypatch.setenv('DOWNTIFY_HA_TOKEN', 'tok')
    monkeypatch.setenv('DOWNTIFY_HA_ENTITY_ID', 'switch.speakers')
    monkeypatch.setenv('DOWNTIFY_HA_AUTO_POWER_ON', 'true')
    eff = effective_local_audio_settings({'local_audio': base})
    assert eff == {
        'enabled': True,
        'default_output': True,
        'backend': 'mpg123',
        'device': 'plughw:1,0',
        'ha_url': 'http://192.168.1.50:8123',
        'ha_token': 'tok',
        'ha_entity_id': 'switch.speakers',
        'ha_auto_power_on': True,
    }


# ── Command builders ─────────────────────────────────────────────────────


def test_runner_command_builders():
    noop = lambda *a, **kw: None  # noqa: E731
    mpg = Mpg123Runner(
        mpg123_bin='/usr/bin/mpg123',
        ffmpeg_bin='/usr/bin/ffmpeg',
        on_progress=noop,
        on_playing=noop,
        on_eof=noop,
        on_error=noop,
    )
    assert mpg.build_remote_command('default') == [
        '/usr/bin/mpg123',
        '-R',
        '-b',
        '0',
        '-o',
        'alsa',
    ]
    assert mpg.build_remote_command('plughw:0,0') == [
        '/usr/bin/mpg123',
        '-R',
        '-b',
        '0',
        '-o',
        'alsa',
        '-a',
        'plughw:0,0',
    ]
    ff_cmd, mp_cmd = mpg.build_pipe_commands(
        '/music/track.flac',
        start_pos=12.5,
        volume=0.5,
        muted=False,
        rate=1.5,
        device='hw:1,0',
    )
    assert '-ss' in ff_cmd
    assert '12.500' in ff_cmd
    assert '-f' in ff_cmd
    assert 'mp3' in ff_cmd
    assert mp_cmd == [
        '/usr/bin/mpg123',
        '-q',
        '-o',
        'alsa',
        '-a',
        'hw:1,0',
        '-',
    ]
    assert (
        local_audio._is_direct_mp3_source(
            'https://rr1---sn-test.googlevideo.com/videoplayback?mime=audio/mp4',
            is_url=True,
        )
        is False
    )

    ap = AplayRunner(
        ffmpeg_bin='/usr/bin/ffmpeg',
        aplay_bin='/usr/bin/aplay',
        on_progress=noop,
        on_playing=noop,
        on_eof=noop,
        on_error=noop,
    )
    ff2, ap2 = ap.build_commands(
        'http://ice1.somafm.com/groovesalad-128-mp3',
        is_url=True,
        start_pos=0.0,
        rate=1.0,
        device='plughw:0,0',
    )
    assert 's16le' in ff2
    assert ap2 == [
        '/usr/bin/aplay',
        '-q',
        '-t',
        'raw',
        '-f',
        'S16_LE',
        '-c',
        '2',
        '-r',
        '44100',
        '--buffer-time=80000',
        '--period-time=20000',
        '-D',
        'plughw:0,0',
    ]
    assert local_audio.perceptual_gain(0.0) == pytest.approx(0.0)
    assert local_audio.perceptual_gain(0.5) == pytest.approx(0.25)
    assert local_audio.perceptual_gain(1.0) == pytest.approx(1.0)

    mpv = MpvRunner(
        mpv_bin='/usr/bin/mpv',
        on_progress=noop,
        on_playing=noop,
        on_eof=noop,
        on_error=noop,
    )
    mpv_cmd = mpv.build_command(
        '/music/song.m4a',
        start_pos=5.0,
        volume=0.75,
        muted=False,
        rate=1.0,
        device='plughw:0,0',
        ipc_path='/tmp/test.sock',
    )
    assert '--ao=alsa' in mpv_cmd
    assert '--audio-device=alsa/plughw:0,0' in mpv_cmd
    assert '--volume=56.2' in mpv_cmd or '--volume=56.3' in mpv_cmd
    assert '--start=5.000' in mpv_cmd


# ── Controller & queue state machine ─────────────────────────────────────


def _make_test_player(
    monkeypatch,
    tmp_path: Path,
    runners: list[_FakeRunner],
    events: list[dict[str, Any]],
) -> LocalAudioPlayer:
    monkeypatch.setattr(
        local_audio,
        'detect_backends',
        lambda: {
            'mpg123': '/usr/bin/mpg123',
            'aplay': None,
            'mpv': None,
            'ffmpeg': '/usr/bin/ffmpeg',
        },
    )

    def factory(backend_name, on_progress, on_playing, on_eof, on_error):
        r = _FakeRunner(
            backend_name,
            on_progress=on_progress,
            on_playing=on_playing,
            on_eof=on_eof,
            on_error=on_error,
        )
        runners.append(r)
        return r

    async def broadcast(msg: dict[str, Any]) -> None:
        events.append(msg)

    async def resolve_stream(video_id: str, duration: float) -> Path:
        del duration
        p = tmp_path / f'{video_id}.m4a'
        p.write_bytes(b'stream')
        return p

    return LocalAudioPlayer(
        resolve_library=lambda rel: (
            tmp_path / rel if (tmp_path / rel).exists() else None
        ),
        resolve_stream=resolve_stream,
        get_settings=lambda: {
            'local_audio': {
                'enabled': True,
                'default_output': False,
                'backend': 'mpg123',
                'device': 'plughw:0,0',
            }
        },
        broadcast=broadcast,
        runner_factory=factory,
    )


def test_local_audio_player_lifecycle_and_eof_advance(monkeypatch, tmp_path):
    song1 = tmp_path / 'a.mp3'
    song2 = tmp_path / 'b.flac'
    song1.write_bytes(b'fake-mp3')
    song2.write_bytes(b'fake-flac')

    runners: list[_FakeRunner] = []
    events: list[dict[str, Any]] = []
    player = _make_test_player(monkeypatch, tmp_path, runners, events)

    async def _run() -> None:
        snap = await player.play(
            playlist=[
                {
                    'file': 'a.mp3',
                    'title': 'Song A',
                    'artist': 'Artist',
                    'duration': 180,
                },
                {
                    'file': 'b.flac',
                    'title': 'Song B',
                    'artist': 'Artist',
                    'duration': 200,
                },
            ],
            index=0,
            volume=0.7,
        )
        assert snap['is_playing'] is True
        assert snap['current_index'] == 0
        assert runners[0].started_with is not None
        assert runners[0].started_with['target'] == str(song1)
        assert runners[0].started_with['device'] == 'plughw:0,0'
        assert runners[0].started_with['volume'] == pytest.approx(0.7)

        snap = await player.pause()
        assert snap['is_playing'] is False
        assert runners[0].paused is True
        snap = await player.resume()
        assert snap['is_playing'] is True
        assert runners[0].paused is False

        snap = await player.seek(42.0)
        assert snap['current_time'] == pytest.approx(42.0)
        assert runners[0].seek_calls == [42.0]
        snap = await player.set_volume(volume=0.4, muted=True)
        assert snap['volume'] == pytest.approx(0.4)
        assert snap['is_muted'] is True
        assert runners[0].volume_calls[-1] == (0.4, True)

        runners[0].trigger_eof()
        await asyncio.sleep(0.05)
        assert player.current_index == 1
        assert len(runners) == 2
        assert runners[1].started_with is not None
        assert runners[1].started_with['target'] == str(song2)

    asyncio.run(_run())


def test_local_audio_player_direct_url_and_stop(monkeypatch, tmp_path):
    runners: list[_FakeRunner] = []
    events: list[dict[str, Any]] = []
    player = _make_test_player(monkeypatch, tmp_path, runners, events)

    async def _run() -> None:
        url = 'http://ice1.somafm.com/groovesalad-128-mp3'
        snap = await player.play_url(url, title='Groove Salad')
        assert snap['is_playing'] is True
        assert snap['playlist'][0]['title'] == 'Groove Salad'
        assert runners[-1].started_with is not None
        assert runners[-1].started_with['target'] == url
        assert runners[-1].started_with['is_url'] is True

        snap = await player.stop()
        assert snap['is_playing'] is False
        assert snap['playlist'] == []
        assert runners[-1].stopped is True
        assert any(e['type'] == 'local_player_state' for e in events)

    asyncio.run(_run())


def test_local_audio_streams_long_youtube_on_the_fly(monkeypatch, tmp_path):
    runners: list[_FakeRunner] = []
    events: list[dict[str, Any]] = []
    direct_yt = (
        'https://rr3---sn-test.googlevideo.com/videoplayback?mime=audio/mp4'
    )
    player = _make_test_player(monkeypatch, tmp_path, runners, events)

    async def _resolve_direct(video_id: str, duration: float) -> str:
        assert video_id == 'dQw4w9WgXcQ'
        assert duration == 5400.0
        return direct_yt

    player._resolve_stream = _resolve_direct

    async def _run() -> None:
        snap = await player.play(
            playlist=[
                {
                    'file': '',
                    'stream': True,
                    'video_id': 'dQw4w9WgXcQ',
                    'title': '90-minute DJ Set',
                    'artist': 'DJ',
                    'duration': 5400,
                }
            ],
            index=0,
        )
        assert snap['is_playing'] is True
        assert runners[-1].started_with is not None
        assert runners[-1].started_with['target'] == direct_yt
        assert runners[-1].started_with['is_url'] is True

    asyncio.run(_run())


# ── HTTP routes ──────────────────────────────────────────────────────────


def test_local_player_http_routes(monkeypatch, tmp_path):
    dist_dir = tmp_path / 'dist'
    dist_dir.mkdir()
    (dist_dir / 'index.html').write_text('<!doctype html>', encoding='utf-8')
    monkeypatch.setenv('DOWNTIFY_DISABLE_AUTH', 'true')
    monkeypatch.setattr(paths, 'DOWNLOAD_DIR', tmp_path / 'downloads')
    monkeypatch.setattr(paths, 'DATABASE_DIR', tmp_path / 'data')
    monkeypatch.setattr(paths, 'WEB_GUI_LOCATION', str(dist_dir))
    monkeypatch.setattr(
        local_audio,
        'detect_backends',
        lambda: {
            'mpg123': '/usr/bin/mpg123',
            'aplay': None,
            'mpv': None,
            'ffmpeg': '/usr/bin/ffmpeg',
        },
    )

    runners: list[_FakeRunner] = []

    def factory(backend_name, on_progress, on_playing, on_eof, on_error):
        r = _FakeRunner(
            backend_name,
            on_progress=on_progress,
            on_playing=on_playing,
            on_eof=on_eof,
            on_error=on_error,
        )
        runners.append(r)
        return r

    app = build_app()
    with TestClient(app) as client:
        assert state.local_player is not None
        state.local_player._runner_factory = factory

        res = client.get('/api/local-player/state')
        assert res.status_code == 200
        body = res.json()
        assert 'devices' in body
        assert body['device'] == 'default'

        res = client.get('/api/local-player/devices')
        assert res.status_code == 200
        assert res.json()['backends']['mpg123'] is True

        # Reject invalid URL
        bad = client.post(
            '/api/local-player/play-url', json={'url': 'file:///etc/passwd'}
        )
        assert bad.status_code == 400

        # Play HTTP stream URL like mpg123 example
        url = 'http://ice1.somafm.com/groovesalad-128-mp3'
        ok = client.post(
            '/api/local-player/play-url',
            json={'url': url, 'title': 'Groove Salad'},
        )
        assert ok.status_code == 200
        assert ok.json()['is_playing'] is True
        assert runners[-1].started_with is not None
        assert runners[-1].started_with['target'] == url

        assert (
            client.post('/api/local-player/pause').json()['is_playing']
            is False
        )
        assert (
            client.post('/api/local-player/resume').json()['is_playing']
            is True
        )
        assert client.post(
            '/api/local-player/volume', json={'volume': 0.5, 'muted': False}
        ).json()['volume'] == pytest.approx(0.5)
        assert client.post('/api/local-player/stop').json()['playlist'] == []


# ── Home Assistant speaker power switch ──────────────────────────────────


class _FakeHttpResponse:
    def __init__(
        self, status_code: int, payload: Any = None, *, bad_json: bool = False
    ) -> None:
        self.status_code = status_code
        self.ok = 200 <= status_code < 300
        self._payload = payload
        self._bad_json = bad_json

    def json(self) -> Any:
        if self._bad_json:
            raise ValueError('bad json')
        return self._payload


def test_ha_speaker_sanitizers_and_rest_calls(monkeypatch):
    assert (
        ha_speaker.sanitize_ha_url('http://192.168.1.50:8123/')
        == 'http://192.168.1.50:8123'
    )
    assert not ha_speaker.sanitize_ha_url('ftp://192.168.1.50')
    assert not ha_speaker.sanitize_ha_url('http://bad\nurl')
    assert (
        ha_speaker.sanitize_ha_entity_id(' Switch.Living_Room_Speakers ')
        == 'switch.living_room_speakers'
    )
    assert not ha_speaker.sanitize_ha_entity_id('switch/bad')
    assert ha_speaker.sanitize_ha_token('  tok123  ') == 'tok123'
    assert not ha_speaker.sanitize_ha_token('tok\n123')

    cfg = {
        'ha_url': 'http://192.168.1.50:8123/',
        'ha_token': 'secret-ha-token',
        'ha_entity_id': 'switch.speakers',
    }
    assert ha_speaker.ha_configured(cfg) is True
    assert ha_speaker.ha_configured({'ha_url': cfg['ha_url']}) is False

    calls: list[tuple[str, str, dict[str, Any]]] = []

    def fake_get(url, *, headers, timeout):
        calls.append(('GET', url, {'headers': headers, 'timeout': timeout}))
        return _FakeHttpResponse(
            200,
            {
                'entity_id': 'switch.speakers',
                'state': 'off',
                'attributes': {'friendly_name': 'Desk Speakers'},
            },
        )

    def fake_post(url, *, headers, json, timeout):
        calls.append((
            'POST',
            url,
            {'headers': headers, 'json': json, 'timeout': timeout},
        ))
        return _FakeHttpResponse(
            200,
            [
                {
                    'entity_id': 'switch.speakers',
                    'state': 'on',
                    'attributes': {'friendly_name': 'Desk Speakers'},
                }
            ],
        )

    monkeypatch.setattr(ha_speaker.requests, 'get', fake_get)
    monkeypatch.setattr(ha_speaker.requests, 'post', fake_post)

    st = ha_speaker.get_speaker_state(cfg)
    assert st == {
        'configured': True,
        'state': 'off',
        'entity_id': 'switch.speakers',
        'friendly_name': 'Desk Speakers',
        'error': '',
    }
    assert calls[0][0] == 'GET'
    assert calls[0][1] == 'http://192.168.1.50:8123/api/states/switch.speakers'
    assert calls[0][2]['headers']['Authorization'] == 'Bearer secret-ha-token'

    res = ha_speaker.set_speaker_state(cfg, 'toggle')
    assert res['state'] == 'on'
    assert res['friendly_name'] == 'Desk Speakers'
    assert not res['error']
    assert calls[1][0] == 'POST'
    assert (
        calls[1][1]
        == 'http://192.168.1.50:8123/api/services/homeassistant/toggle'
    )
    assert calls[1][2]['json'] == {'entity_id': 'switch.speakers'}

    test_res = ha_speaker.test_ha_connection(cfg)
    assert test_res['ok'] is True
    assert test_res['state'] == 'off'

    with pytest.raises(ValueError, match='action must be'):
        ha_speaker.set_speaker_state(cfg, 'reboot')

    monkeypatch.setattr(
        ha_speaker.requests,
        'get',
        lambda *a, **kw: _FakeHttpResponse(401),
    )
    unauth = ha_speaker.get_speaker_state(cfg)
    assert '401' in unauth['error']


def test_ha_speaker_auto_power_on_on_playback_start(monkeypatch, tmp_path):
    song = tmp_path / 'track.mp3'
    song.write_bytes(b'fake-mp3')
    runners: list[_FakeRunner] = []
    events: list[dict[str, Any]] = []
    power_calls: list[str] = []

    def fake_set(cfg: dict[str, Any], action: str) -> dict[str, Any]:
        del cfg
        power_calls.append(action)
        return {
            'configured': True,
            'state': 'on',
            'entity_id': 'switch.speakers',
            'friendly_name': 'Desk Speakers',
            'error': '',
        }

    monkeypatch.setattr(local_audio, 'set_speaker_state', fake_set)
    player = _make_test_player(monkeypatch, tmp_path, runners, events)
    player._get_settings = lambda: {
        'local_audio': {
            'enabled': True,
            'default_output': False,
            'backend': 'mpg123',
            'device': 'default',
            'ha_url': 'http://192.168.1.50:8123',
            'ha_token': 'secret-token',
            'ha_entity_id': 'switch.speakers',
            'ha_auto_power_on': True,
        }
    }

    async def _run() -> None:
        snap = await player.play(
            playlist=[{'file': 'track.mp3', 'title': 'T', 'artist': 'A'}],
            index=0,
        )
        assert snap['speaker_configured'] is True
        assert 'ha_token' not in snap
        await asyncio.sleep(0.05)
        assert power_calls == ['on']
        assert any(
            e.get('type') == 'local_player_speaker'
            and e['speaker']['state'] == 'on'
            for e in events
        )

    asyncio.run(_run())


def test_ha_speaker_http_routes_and_token_privacy(monkeypatch, tmp_path):
    dist_dir = tmp_path / 'dist'
    dist_dir.mkdir()
    (dist_dir / 'index.html').write_text('<!doctype html>', encoding='utf-8')
    secret_token = 'super-secret-ha-llat-token'
    monkeypatch.setenv('DOWNTIFY_DISABLE_AUTH', 'true')
    monkeypatch.setenv('DOWNTIFY_HA_URL', 'http://192.168.1.50:8123')
    monkeypatch.setenv('DOWNTIFY_HA_TOKEN', secret_token)
    monkeypatch.setenv('DOWNTIFY_HA_ENTITY_ID', 'switch.speakers')
    monkeypatch.setattr(paths, 'DOWNLOAD_DIR', tmp_path / 'downloads')
    monkeypatch.setattr(paths, 'DATABASE_DIR', tmp_path / 'data')
    monkeypatch.setattr(paths, 'WEB_GUI_LOCATION', str(dist_dir))

    speaker_power = {'state': 'off'}

    def fake_get(cfg):
        assert cfg['ha_token'] == secret_token
        return {
            'configured': True,
            'state': speaker_power['state'],
            'entity_id': cfg['ha_entity_id'],
            'friendly_name': 'Studio Monitors',
            'error': '',
        }

    def fake_set(cfg, action):
        assert cfg['ha_token'] == secret_token
        if action == 'toggle':
            speaker_power['state'] = (
                'on' if speaker_power['state'] == 'off' else 'off'
            )
        else:
            speaker_power['state'] = action
        return {
            'configured': True,
            'state': speaker_power['state'],
            'entity_id': cfg['ha_entity_id'],
            'friendly_name': 'Studio Monitors',
            'error': '',
        }

    monkeypatch.setattr(ha_speaker, 'get_speaker_state', fake_get)
    monkeypatch.setattr(ha_speaker, 'set_speaker_state', fake_set)

    app = build_app()
    with TestClient(app) as client:
        st_res = client.get('/api/local-player/state')
        assert st_res.status_code == 200
        assert st_res.json()['speaker_configured'] is True
        assert secret_token not in st_res.text

        dev_res = client.get('/api/local-player/devices')
        assert dev_res.status_code == 200
        assert secret_token not in dev_res.text

        get_res = client.get('/api/local-player/speaker')
        assert get_res.status_code == 200
        assert get_res.json()['state'] == 'off'
        assert secret_token not in get_res.text

        toggle_res = client.post(
            '/api/local-player/speaker', json={'action': 'toggle'}
        )
        assert toggle_res.status_code == 200
        assert toggle_res.json()['state'] == 'on'
        assert secret_token not in toggle_res.text

        bad_res = client.post(
            '/api/local-player/speaker', json={'action': 'invalid'}
        )
        assert bad_res.status_code == 400

        test_res = client.post(
            '/api/local-player/speaker/test',
            json={
                'ha_url': 'http://192.168.1.50:8123',
                'ha_token': secret_token,
                'ha_entity_id': 'switch.speakers',
            },
        )
        assert test_res.status_code == 200
        assert test_res.json()['ok'] is True
        assert test_res.json()['friendly_name'] == 'Studio Monitors'
        assert secret_token not in test_res.text


def test_local_audio_player_persists_volume_across_restarts(
    monkeypatch, tmp_path
):
    song = tmp_path / 'song.mp3'
    song.write_bytes(b'fake-mp3')
    state_file = tmp_path / 'local_player_state.json'
    runners: list[_FakeRunner] = []
    events: list[dict[str, Any]] = []

    p1 = _make_test_player(monkeypatch, tmp_path, runners, events)
    p1._state_path = state_file

    async def _run() -> None:
        await p1.set_volume(volume=0.32, muted=True)
        assert state_file.is_file()

        p2 = LocalAudioPlayer(
            resolve_library=p1._resolve_library,
            resolve_stream=p1._resolve_stream,
            get_settings=p1._get_settings,
            broadcast=p1._broadcast,
            runner_factory=p1._runner_factory,
            state_path=state_file,
        )
        assert p2.volume == pytest.approx(0.32)
        assert p2.is_muted is True

        snap = await p2.play(
            playlist=[{'file': 'song.mp3', 'title': 'S', 'artist': 'A'}],
            index=0,
        )
        assert snap['volume'] == pytest.approx(0.32)
        assert snap['is_muted'] is True
        assert runners[-1].started_with is not None
        assert runners[-1].started_with['volume'] == pytest.approx(0.32)

    asyncio.run(_run())


def test_local_audio_player_records_listen_after_threshold_and_ignores_seeks(
    monkeypatch, tmp_path
):
    song = tmp_path / 'song.mp3'
    song.write_bytes(b'fake-mp3')
    runners: list[_FakeRunner] = []
    events: list[dict[str, Any]] = []
    recorded: list[tuple[dict[str, Any], int, str]] = []

    async def on_listen(
        track: dict[str, Any], user_id: int, play_id: str
    ) -> None:
        recorded.append((track, user_id, play_id))

    player = _make_test_player(monkeypatch, tmp_path, runners, events)
    player._on_listen = on_listen
    player.set_active_user(7)

    async def _run() -> None:
        await player.play(
            playlist=[
                {
                    'file': 'song.mp3',
                    'title': 'Midnight',
                    'artist': 'Air',
                    'album': 'Moon Safari',
                    'duration': 100,
                }
            ],
            index=0,
        )
        # Jumping straight past the halfway mark must NOT count as a listen.
        await player.seek(60.0)
        runners[-1]._on_progress(61.0, 100.0)
        await asyncio.sleep(0.02)
        assert not recorded

        # Now actually play 50 seconds in realistic 2-second ticks.
        pos = 61.0
        for _ in range(25):
            pos += 2.0
            runners[-1]._on_progress(pos, 100.0)
        await asyncio.sleep(0.05)
        assert len(recorded) == 1
        tr, uid, pid = recorded[0]
        assert uid == 7
        assert pid.startswith('local-')
        assert tr['title'] == 'Midnight'

        # Further ticks on the same play must not double-count.
        runners[-1]._on_progress(pos + 2.0, 100.0)
        await asyncio.sleep(0.02)
        assert len(recorded) == 1

    asyncio.run(_run())


def test_local_player_http_records_library_and_stream_into_stats(
    monkeypatch, tmp_path
):
    dist_dir = tmp_path / 'dist'
    dist_dir.mkdir()
    (dist_dir / 'index.html').write_text('<!doctype html>', encoding='utf-8')
    dl_dir = tmp_path / 'downloads'
    dl_dir.mkdir()
    (dl_dir / 'song.mp3').write_bytes(b'fake-mp3')
    monkeypatch.setenv('DOWNTIFY_DISABLE_AUTH', 'true')
    monkeypatch.setattr(paths, 'DOWNLOAD_DIR', dl_dir)
    monkeypatch.setattr(paths, 'DATABASE_DIR', tmp_path / 'data')
    monkeypatch.setattr(paths, 'WEB_GUI_LOCATION', str(dist_dir))
    monkeypatch.setattr(
        local_audio,
        'detect_backends',
        lambda: {
            'mpg123': '/usr/bin/mpg123',
            'aplay': None,
            'mpv': None,
            'ffmpeg': '/usr/bin/ffmpeg',
        },
    )

    runners: list[_FakeRunner] = []

    def factory(backend_name, on_progress, on_playing, on_eof, on_error):
        r = _FakeRunner(
            backend_name,
            on_progress=on_progress,
            on_playing=on_playing,
            on_eof=on_eof,
            on_error=on_error,
        )
        runners.append(r)
        return r

    app = build_app()
    with TestClient(app) as client:
        assert state.local_player is not None
        state.local_player._runner_factory = factory

        async def _fake_resolve(video_id: str, duration: float) -> str:
            del video_id, duration
            return 'https://example.invalid/audio.m4a'

        state.local_player._resolve_stream = _fake_resolve

        # 1) Play a library file on server speakers and advance past 50%.
        res = client.post(
            '/api/local-player/play',
            json={
                'playlist': [
                    {
                        'file': 'song.mp3',
                        'title': 'Playground Love',
                        'artist': 'Air',
                        'album': 'Virgin Suicides',
                        'genre': 'Electronic',
                        'duration': 60,
                    }
                ],
                'index': 0,
            },
        )
        assert res.status_code == 200
        for sec in range(2, 34, 2):
            runners[-1]._on_progress(float(sec), 60.0)

        # 2) Play a streamed YouTube track and advance past 50%.
        res2 = client.post(
            '/api/local-player/play',
            json={
                'playlist': [
                    {
                        'file': '',
                        'stream': True,
                        'video_id': 'dQw4w9WgXcQ',
                        'title': 'Teardrop',
                        'artist': 'Massive Attack',
                        'album': 'Mezzanine',
                        'duration': 60,
                    }
                ],
                'index': 0,
            },
        )
        assert res2.status_code == 200
        for sec in range(2, 34, 2):
            runners[-1]._on_progress(float(sec), 60.0)

        # Verify Stats reports both server-side plays (even with no browser tab).
        stats_res = client.get('/api/stats?days=30')
        assert stats_res.status_code == 200
        body = stats_res.json()
        assert body['listening']['plays'] == 2
        artists = {row['name'] for row in body['listening']['top_artists']}
        assert artists == {'Air', 'Massive Attack'}
