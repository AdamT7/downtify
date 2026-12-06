"""HTTP routes: local server-side Linux (ALSA) audio player.

* ``GET  /api/local-player/state`` (current playback state + host capabilities)
* ``GET  /api/local-player/devices`` (detected ALSA devices & backends)
* ``POST /api/local-player/play`` (load queue/track and start playback)
* ``POST /api/local-player/play-url`` (play a direct http/https stream URL,
  e.g. ``http://ice1.somafm.com/groovesalad-128-mp3``)
* ``POST /api/local-player/pause``, ``resume``, ``stop``, ``next``, ``prev``
* ``POST /api/local-player/seek`` (body ``{position}``)
* ``POST /api/local-player/volume`` (body ``{volume?, muted?}``)
* ``POST /api/local-player/rate`` (body ``{rate}``)
* ``POST /api/local-player/mode`` (body ``{shuffle?, repeat?}``)
* ``PUT  /api/local-player/queue`` (body ``{playlist, current_index?, context?}``)
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request

from downtify.core import paths
from downtify.player import ha_speaker
from downtify.player import stream as stream_mod
from downtify.player.local_audio import (
    LocalAudioPlayer,
    effective_local_audio_settings,
    validate_stream_url,
)
from downtify.player.play_history import clean_play_id, play_row
from downtify.services import listens
from downtify.services import state as app_state
from downtify.services.state import state
from downtify.web import deps
from downtify.web.static import read_library_file

router = APIRouter()


def _require_local_player() -> LocalAudioPlayer:
    if state.local_player is None:
        state.local_player = build_local_player()
    return state.local_player


def _listen_artist(track: dict[str, Any]) -> str:
    album_artist = str(track.get('albumArtist') or '').strip()
    if album_artist:
        return album_artist
    artists = track.get('artists')
    if isinstance(artists, list):
        for item in artists:
            name = str(item or '').strip()
            if name:
                return name
    return str(track.get('artist') or '').strip()


async def _record_local_listen(
    track: dict[str, Any], user_id: int, play_id: str
) -> None:
    if user_id <= 0 or track.get('isPodcast') or track.get('isPreview'):
        return
    artist = _listen_artist(track)
    if not artist:
        return
    file_path = str(track.get('file') or '').strip()
    if file_path:
        if state.discover is not None:
            await asyncio.to_thread(
                state.discover.record_listen, artist, None, play_id, user_id
            )
        await asyncio.to_thread(
            listens.note_play, track, artist, None, None, play_id, user_id
        )
        return
    title = str(track.get('title') or '').strip()
    if track.get('stream') and title and state.play_history is not None:
        row = play_row(
            artist=artist,
            title=title,
            album=track.get('album', ''),
            genre=track.get('genre', ''),
            seconds=track.get('duration', 0),
        )
        if row['artist_key']:
            await asyncio.to_thread(
                state.play_history.record,
                user_id,
                row,
                None,
                clean_play_id(play_id),
            )


def build_local_player() -> LocalAudioPlayer:
    """Create the process-wide :class:`LocalAudioPlayer` bound to ``state``."""

    async def _resolve_stream(video_id: str, duration: float) -> Path | str:
        del duration
        cache = state.stream_cache
        if cache is not None:
            cached = await asyncio.to_thread(cache.cached_path, video_id)
            if cached is not None:
                return cached
        cookies = await asyncio.to_thread(
            stream_mod.resolve_cookies_file, state.cookies_store
        )
        resolved = await asyncio.to_thread(
            stream_mod.stream_url_for_video, video_id, cookies_file=cookies
        )
        return str(resolved['url'])

    return LocalAudioPlayer(
        resolve_library=read_library_file,
        resolve_stream=_resolve_stream,
        get_settings=lambda: state.settings,
        broadcast=state.connections.broadcast,
        state_path=paths.DATABASE_DIR / 'local_player_state.json',
        on_listen=_record_local_listen,
    )


def _float_or_none(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=400, detail='Expected a number'
        ) from exc


def _int_or_none(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=400, detail='Expected an integer'
        ) from exc


@router.get('/api/local-player/state')
def local_player_state_endpoint() -> dict[str, Any]:
    """Current local Linux audio playback state and host capabilities."""

    snap = _require_local_player().snapshot(include_devices=True)
    snap['max_track_duration_seconds'] = app_state.max_track_duration_seconds()
    return snap


@router.get('/api/local-player/devices')
def local_player_devices_endpoint() -> dict[str, Any]:
    """Detected ALSA audio output devices and installed backends."""

    return _require_local_player().capabilities()


@router.post('/api/local-player/play')
async def local_player_play_endpoint(request: Request) -> dict[str, Any]:
    """Start (or replace) playback on the server's local audio output."""

    payload = await deps.json_object(request)
    player = _require_local_player()
    player.set_active_user(deps.request_user_id(request))
    playlist = payload.get('playlist')
    if playlist is not None and not isinstance(playlist, list):
        raise HTTPException(
            status_code=400, detail='playlist must be a list of tracks'
        )
    track = payload.get('track')
    if track is not None and not isinstance(track, dict):
        raise HTTPException(status_code=400, detail='track must be an object')
    position = _float_or_none(payload.get('position')) or 0.0
    index = _int_or_none(payload.get('index'))
    volume = _float_or_none(payload.get('volume'))
    rate = _float_or_none(payload.get('playback_rate'))
    shuffle = (
        bool(payload['shuffle'])
        if 'shuffle' in payload and payload['shuffle'] is not None
        else None
    )
    muted = (
        bool(payload['muted'])
        if 'muted' in payload and payload['muted'] is not None
        else None
    )
    repeat = (
        str(payload['repeat']).strip()
        if payload.get('repeat') is not None
        else None
    )
    autoplay = bool(payload.get('autoplay', True))
    context = payload['context'] if 'context' in payload else ...
    try:
        return await player.play(
            playlist=playlist,
            index=index,
            track=track,
            position=position,
            shuffle=shuffle,
            repeat=repeat,
            context=context,
            volume=volume,
            muted=muted,
            playback_rate=rate,
            autoplay=autoplay,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post('/api/local-player/play-url')
async def local_player_play_url_endpoint(request: Request) -> dict[str, Any]:
    """Play a direct ``http://`` or ``https://`` audio stream on ALSA."""

    payload = await deps.json_object(request)
    raw_url = str(payload.get('url') or '').strip()
    try:
        valid_url = validate_stream_url(raw_url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    player = _require_local_player()
    return await player.play_url(
        valid_url,
        title=str(payload.get('title') or ''),
        artist=str(payload.get('artist') or ''),
        cover=str(payload.get('cover') or ''),
    )


@router.post('/api/local-player/pause')
async def local_player_pause_endpoint() -> dict[str, Any]:
    """Pause local playback."""

    return await _require_local_player().pause()


@router.post('/api/local-player/resume')
async def local_player_resume_endpoint(request: Request) -> dict[str, Any]:
    """Resume paused local playback."""

    player = _require_local_player()
    player.set_active_user(deps.request_user_id(request))
    return await player.resume()


@router.post('/api/local-player/stop')
async def local_player_stop_endpoint() -> dict[str, Any]:
    """Stop local playback and clear the server queue."""

    return await _require_local_player().stop()


@router.post('/api/local-player/next')
async def local_player_next_endpoint(request: Request) -> dict[str, Any]:
    """Advance to the next track in the server queue."""

    player = _require_local_player()
    player.set_active_user(deps.request_user_id(request))
    return await player.next_track()


@router.post('/api/local-player/prev')
async def local_player_prev_endpoint(request: Request) -> dict[str, Any]:
    """Restart the current track (>3s) or jump to the previous track."""

    player = _require_local_player()
    player.set_active_user(deps.request_user_id(request))
    return await player.prev_track()


@router.post('/api/local-player/seek')
async def local_player_seek_endpoint(request: Request) -> dict[str, Any]:
    """Seek to ``position`` seconds in the current track."""

    payload = await deps.json_object(request)
    pos = _float_or_none(payload.get('position'))
    if pos is None:
        raise HTTPException(status_code=400, detail='position is required')
    return await _require_local_player().seek(pos)


@router.post('/api/local-player/volume')
async def local_player_volume_endpoint(request: Request) -> dict[str, Any]:
    """Adjust local playback ``volume`` (0..1) and/or ``muted`` state."""

    payload = await deps.json_object(request)
    vol = _float_or_none(payload.get('volume'))
    muted = (
        bool(payload['muted'])
        if 'muted' in payload and payload['muted'] is not None
        else None
    )
    return await _require_local_player().set_volume(volume=vol, muted=muted)


@router.post('/api/local-player/rate')
async def local_player_rate_endpoint(request: Request) -> dict[str, Any]:
    """Set playback speed (0.5..3.0)."""

    payload = await deps.json_object(request)
    rate = _float_or_none(payload.get('rate'))
    if rate is None:
        raise HTTPException(status_code=400, detail='rate is required')
    return await _require_local_player().set_rate(rate)


@router.post('/api/local-player/mode')
async def local_player_mode_endpoint(request: Request) -> dict[str, Any]:
    """Update ``shuffle`` and/or ``repeat`` (``off`` | ``all`` | ``one``)."""

    payload = await deps.json_object(request)
    shuffle = (
        bool(payload['shuffle'])
        if 'shuffle' in payload and payload['shuffle'] is not None
        else None
    )
    repeat = (
        str(payload['repeat']).strip()
        if payload.get('repeat') is not None
        else None
    )
    if repeat is not None and repeat not in {'off', 'all', 'one'}:
        raise HTTPException(
            status_code=400, detail='repeat must be off, all, or one'
        )
    return await _require_local_player().set_mode(
        shuffle=shuffle, repeat=repeat
    )


@router.put('/api/local-player/queue')
async def local_player_queue_endpoint(request: Request) -> dict[str, Any]:
    """Replace the server queue without restarting the active track."""

    payload = await deps.json_object(request)
    playlist = payload.get('playlist')
    if not isinstance(playlist, list):
        raise HTTPException(
            status_code=400, detail='playlist must be a list of tracks'
        )
    idx = _int_or_none(payload.get('current_index'))
    context = payload['context'] if 'context' in payload else ...
    return await _require_local_player().update_queue(
        playlist, current_index=idx, context=context
    )


@router.get('/api/local-player/speaker')
async def local_player_speaker_state_endpoint() -> dict[str, Any]:
    """Current power state of the Home Assistant speaker switch."""

    cfg = effective_local_audio_settings(state.settings)
    return await asyncio.to_thread(ha_speaker.get_speaker_state, cfg)


@router.post('/api/local-player/speaker')
async def local_player_speaker_action_endpoint(
    request: Request,
) -> dict[str, Any]:
    """Turn ``on``, turn ``off``, or ``toggle`` the Home Assistant speaker."""

    payload = await deps.json_object(request)
    action = str(payload.get('action') or 'toggle').strip().lower()
    if action not in ha_speaker.VALID_SPEAKER_ACTIONS:
        raise HTTPException(
            status_code=400, detail=f'Unsupported speaker action: {action!r}'
        )
    cfg = effective_local_audio_settings(state.settings)
    try:
        result = await asyncio.to_thread(
            ha_speaker.set_speaker_state, cfg, action
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await state.connections.broadcast({
        'type': 'local_player_speaker',
        'speaker': result,
    })
    return result


@router.post('/api/local-player/speaker/test')
async def local_player_speaker_test_endpoint(
    request: Request,
) -> dict[str, Any]:
    """Test Home Assistant speaker credentials from the Settings form."""

    payload = await deps.json_object(request)
    saved = effective_local_audio_settings(state.settings)
    cfg = {
        'ha_url': payload.get('ha_url', saved['ha_url']),
        'ha_token': payload.get('ha_token', saved['ha_token']),
        'ha_entity_id': payload.get('ha_entity_id', saved['ha_entity_id']),
    }
    return await asyncio.to_thread(ha_speaker.test_ha_connection, cfg)
