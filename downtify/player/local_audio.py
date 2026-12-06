"""Server-side local audio playback on Linux (ALSA).

Plays library files, cached YouTube streams, podcasts and direct HTTP/HTTPS
audio streams (for example ``http://ice1.somafm.com/groovesalad-128-mp3``)
directly through the Linux host's speakers instead of the remote browser.

Three Linux ALSA backends are supported and selected automatically (or picked
explicitly in Settings / ``DOWNTIFY_LOCAL_AUDIO_BACKEND``):

* ``mpv``: ``mpv --no-video --ao=alsa`` with JSON IPC for live seek, pause,
  volume, speed and position reporting across every audio format.
* ``aplay``: ``ffmpeg`` decoding any format to 44.1 kHz stereo S16_LE PCM,
  scaled in real time for low-latency volume/mute and piped into
  ``aplay -q -t raw -f S16_LE -c 2 -r 44100``.
* ``mpg123``: ``mpg123 -R -o alsa`` for direct MP3 files and HTTP MP3 streams
  (live pause, seek, volume and frame position), falling back to
  ``ffmpeg -f mp3 - | mpg123 -q -o alsa -`` for non-MP3 formats (M4A, FLAC,
  Opus, Ogg, WAV, WebM) or non-1x playback speed.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import random
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from array import array
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, unquote, urlparse

from loguru import logger
from mutagen import File as _mutagen_file

from downtify.player.ha_speaker import (
    ha_configured,
    sanitize_ha_entity_id,
    sanitize_ha_token,
    sanitize_ha_url,
    set_speaker_state,
)

VALID_BACKENDS = ('auto', 'mpg123', 'aplay', 'mpv')
DEFAULT_DEVICE = 'default'
PCM_SAMPLE_RATE = 44100
PCM_CHANNELS = 2
PCM_BYTES_PER_SAMPLE = 2
PCM_BYTES_PER_SECOND = PCM_SAMPLE_RATE * PCM_CHANNELS * PCM_BYTES_PER_SAMPLE
PCM_CHUNK_BYTES = (
    2048  # ~11.6 ms at 44.1 kHz stereo 16-bit for fast volume response
)
ALSA_BUFFER_US = 80000  # 80 ms ALSA ring buffer (default is 500 ms)
ALSA_PERIOD_US = 20000  # 20 ms ALSA period
LISTEN_MIN_DURATION = 30.0
LISTEN_MAX_SECONDS = 240.0
_LISTEN_MAX_TICK = 3.5

_DEVICE_RE = re.compile(r'^[A-Za-z0-9_.:,=/-]{1,128}$')
_NON_MP3_EXTS = frozenset({
    '.m4a',
    '.mp4',
    '.aac',
    '.flac',
    '.opus',
    '.ogg',
    '.oga',
    '.wav',
    '.webm',
    '.wma',
    '.alac',
    '.aiff',
    '.aif',
})

DEFAULT_LOCAL_AUDIO_SETTINGS: dict[str, Any] = {
    'enabled': True,
    'default_output': False,
    'backend': 'auto',
    'device': DEFAULT_DEVICE,
    'ha_url': '',
    'ha_token': '',
    'ha_entity_id': '',
    'ha_auto_power_on': False,
}


def _env_bool(name: str) -> Optional[bool]:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return None
    val = raw.strip().lower()
    if val in {'1', 'true', 'yes', 'on'}:
        return True
    if val in {'0', 'false', 'no', 'off'}:
        return False
    return None


def sanitize_device(value: Any) -> str:
    """Clean an ALSA device name (``default`` when invalid or empty)."""

    text = str(value or '').strip()
    if not text or text.startswith('-') or not _DEVICE_RE.fullmatch(text):
        return DEFAULT_DEVICE
    return text


def sanitize_backend(value: Any) -> str:
    """Clean a backend choice into one of :data:`VALID_BACKENDS`."""

    text = str(value or '').strip().lower()
    return text if text in VALID_BACKENDS else 'auto'


def normalize_local_audio_settings(raw: Any) -> dict[str, Any]:
    """Normalize a ``local_audio`` settings block into a clean dict."""

    src = raw if isinstance(raw, dict) else {}
    return {
        'enabled': (
            bool(src['enabled'])
            if 'enabled' in src
            else DEFAULT_LOCAL_AUDIO_SETTINGS['enabled']
        ),
        'default_output': (
            bool(src['default_output'])
            if 'default_output' in src
            else DEFAULT_LOCAL_AUDIO_SETTINGS['default_output']
        ),
        'backend': sanitize_backend(src.get('backend', 'auto')),
        'device': sanitize_device(src.get('device', DEFAULT_DEVICE)),
        'ha_url': sanitize_ha_url(src.get('ha_url', '')),
        'ha_token': sanitize_ha_token(src.get('ha_token', '')),
        'ha_entity_id': sanitize_ha_entity_id(src.get('ha_entity_id', '')),
        'ha_auto_power_on': (
            bool(src['ha_auto_power_on'])
            if 'ha_auto_power_on' in src
            else DEFAULT_LOCAL_AUDIO_SETTINGS['ha_auto_power_on']
        ),
    }


def effective_local_audio_settings(
    settings: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Effective local audio config (environment variables override saved)."""

    block = settings.get('local_audio') if isinstance(settings, dict) else None
    cfg = normalize_local_audio_settings(block)
    env_enabled = _env_bool('DOWNTIFY_LOCAL_AUDIO')
    if env_enabled is not None:
        cfg['enabled'] = env_enabled
    env_default = _env_bool('DOWNTIFY_LOCAL_AUDIO_DEFAULT')
    if env_default is not None:
        cfg['default_output'] = env_default
    env_backend = os.getenv('DOWNTIFY_LOCAL_AUDIO_BACKEND', '').strip()
    if env_backend:
        cfg['backend'] = sanitize_backend(env_backend)
    env_device = os.getenv('DOWNTIFY_LOCAL_AUDIO_DEVICE', '').strip()
    if env_device:
        cfg['device'] = sanitize_device(env_device)
    env_ha_url = os.getenv('DOWNTIFY_HA_URL', '').strip()
    if env_ha_url:
        cfg['ha_url'] = sanitize_ha_url(env_ha_url)
    env_ha_token = os.getenv('DOWNTIFY_HA_TOKEN', '').strip()
    if env_ha_token:
        cfg['ha_token'] = sanitize_ha_token(env_ha_token)
    env_ha_entity = os.getenv('DOWNTIFY_HA_ENTITY_ID', '').strip()
    if env_ha_entity:
        cfg['ha_entity_id'] = sanitize_ha_entity_id(env_ha_entity)
    env_ha_auto = _env_bool('DOWNTIFY_HA_AUTO_POWER_ON')
    if env_ha_auto is not None:
        cfg['ha_auto_power_on'] = env_ha_auto
    return cfg


def validate_stream_url(url: str) -> str:
    """Validate an external HTTP(S) audio stream URL."""

    candidate = str(url or '').strip()
    if not candidate or len(candidate) > 2048:
        raise ValueError('Stream URL is empty or too long')
    if any(ch in candidate for ch in ('\r', '\n', '\x00')):
        raise ValueError('Stream URL contains invalid characters')
    parsed = urlparse(candidate)
    if parsed.scheme.lower() not in {'http', 'https'} or not parsed.netloc:
        raise ValueError('Only http:// and https:// stream URLs are supported')
    return candidate


def perceptual_gain(volume: float) -> float:
    """Map linear UI slider ``volume`` in ``[0, 1]`` to perceptual gain.

    Human hearing is logarithmic; squaring the slider gives fine-grained
    control at quiet/medium levels instead of cramming usable range into
    the bottom 15% of the bar.
    """

    v = max(0.0, min(1.0, float(volume)))
    return v * v


def scale_pcm_s16le(data: bytes, gain: float) -> bytes:
    """Scale signed 16-bit little-endian PCM bytes by *gain* in ``[0, 1]``."""

    if not data:
        return b''
    usable = len(data) - (len(data) % 2)
    if usable <= 0:
        return b''
    clipped = max(0.0, min(1.0, float(gain)))
    if clipped <= 0.0:
        return b'\x00' * usable
    if clipped >= 0.999:
        return data[:usable]
    samples = array('h')
    samples.frombytes(data[:usable])
    if sys.byteorder != 'little':
        samples.byteswap()
    scaled = array('h', (int(sample * clipped) for sample in samples))
    if sys.byteorder != 'little':
        scaled.byteswap()
    return scaled.tobytes()


def parse_aplay_list_output(output: str) -> list[dict[str, str]]:
    """Parse ``aplay -L`` output into ``[{id, label}]`` entries."""

    devices: list[dict[str, str]] = []
    seen: set[str] = set()
    current_id = ''
    current_desc: list[str] = []

    def _flush() -> None:
        nonlocal current_id, current_desc
        if not current_id or current_id in seen:
            current_id = ''
            current_desc = []
            return
        if current_id == 'null':
            current_id = ''
            current_desc = []
            return
        seen.add(current_id)
        desc = ' — '.join(part for part in current_desc if part)
        label = f'{current_id} ({desc})' if desc else current_id
        devices.append({'id': current_id, 'label': label})
        current_id = ''
        current_desc = []

    for raw_line in output.splitlines():
        if not raw_line.strip():
            continue
        if raw_line[0].isspace():
            if current_id:
                current_desc.append(raw_line.strip())
        else:
            _flush()
            candidate = raw_line.strip()
            if _DEVICE_RE.fullmatch(candidate) and not candidate.startswith(
                '-'
            ):
                current_id = candidate
    _flush()
    return devices


def parse_proc_asound_pcm(content: str) -> list[dict[str, str]]:
    """Parse ``/proc/asound/pcm`` playback lines into ALSA ``plughw`` IDs."""

    devices: list[dict[str, str]] = []
    seen: set[str] = set()
    for line in content.splitlines():
        if 'playback' not in line.lower():
            continue
        parts = [p.strip() for p in line.split(':')]
        if len(parts) < 2:
            continue
        match = re.fullmatch(r'(\d+)-(\d+)', parts[0])
        if not match:
            continue
        card, dev = int(match.group(1)), int(match.group(2))
        dev_id = f'plughw:{card},{dev}'
        if dev_id in seen:
            continue
        seen.add(dev_id)
        name = parts[1] if len(parts) > 1 and parts[1] else dev_id
        devices.append({'id': dev_id, 'label': f'{dev_id} ({name})'})
    return devices


def list_alsa_devices() -> list[dict[str, str]]:
    """List ALSA output devices on Linux (always includes ``default``)."""

    devices: list[dict[str, str]] = [
        {'id': DEFAULT_DEVICE, 'label': 'default (System default ALSA output)'}
    ]
    seen = {DEFAULT_DEVICE}

    if sys.platform.startswith('linux'):
        aplay_bin = shutil.which('aplay')
        if aplay_bin:
            try:
                proc = subprocess.run(
                    [aplay_bin, '-L'],
                    capture_output=True,
                    text=True,
                    timeout=3,
                    check=False,
                )
                for item in parse_aplay_list_output(proc.stdout or ''):
                    if item['id'] not in seen:
                        seen.add(item['id'])
                        devices.append(item)
            except Exception:
                logger.opt(exception=True).debug('aplay -L failed')
        pcm_path = Path('/proc/asound/pcm')
        if pcm_path.is_file():
            try:
                for item in parse_proc_asound_pcm(
                    pcm_path.read_text(encoding='utf-8', errors='replace')
                ):
                    if item['id'] not in seen:
                        seen.add(item['id'])
                        devices.append(item)
            except OSError:
                pass
    return devices


def detect_backends() -> dict[str, Optional[str]]:
    """Locate local audio binaries on ``PATH``."""

    return {
        'mpg123': shutil.which('mpg123'),
        'aplay': shutil.which('aplay'),
        'mpv': shutil.which('mpv'),
        'ffmpeg': shutil.which('ffmpeg'),
    }


def resolve_backend_name(
    preferred: str,
    bins: Optional[dict[str, Optional[str]]] = None,
) -> Optional[str]:
    """Choose the concrete backend name for *preferred* and available *bins*."""

    found = bins if bins is not None else detect_backends()
    choice = sanitize_backend(preferred)
    if choice == 'mpv':
        return 'mpv' if found.get('mpv') else None
    if choice == 'aplay':
        return (
            'aplay' if (found.get('aplay') and found.get('ffmpeg')) else None
        )
    if choice == 'mpg123':
        return 'mpg123' if found.get('mpg123') else None
    # Auto order: mpv -> aplay+ffmpeg -> mpg123
    if found.get('mpv'):
        return 'mpv'
    if found.get('aplay') and found.get('ffmpeg'):
        return 'aplay'
    if found.get('mpg123'):
        return 'mpg123'
    return None


def detect_local_audio(
    preferred_backend: str = 'auto',
) -> dict[str, Any]:
    """Snapshot of Linux ALSA local audio capabilities on this host."""

    is_linux = sys.platform.startswith('linux')
    has_snd = is_linux and Path('/dev/snd').exists()
    bins = detect_backends()
    selected = resolve_backend_name(preferred_backend, bins)
    available = bool(is_linux and selected is not None)
    return {
        'platform': sys.platform,
        'is_linux': is_linux,
        'has_snd_device': has_snd,
        'backends': {name: bool(path) for name, path in bins.items()},
        'resolved_backend': selected or '',
        'available': available,
        'devices': list_alsa_devices(),
    }


def _probe_duration(path: Path) -> float:
    try:
        audio = _mutagen_file(path)
        if audio is not None and audio.info is not None:
            length = float(getattr(audio.info, 'length', 0) or 0)
            if length > 0:
                return length
    except Exception:
        pass
    return 0.0


def _terminate_proc(proc: Optional[subprocess.Popen[Any]]) -> None:
    if proc is None:
        return
    with contextlib.suppress(Exception):
        if proc.stdin is not None:
            proc.stdin.close()
    if proc.poll() is None:
        with contextlib.suppress(OSError):
            proc.terminate()
        try:
            proc.wait(timeout=1.5)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(OSError):
                proc.kill()
            with contextlib.suppress(Exception):
                proc.wait(timeout=1.0)
    for pipe in (proc.stdout, proc.stderr):
        if pipe is not None:
            with contextlib.suppress(Exception):
                pipe.close()


def _atempo_filter(rate: float) -> str:
    """Build an ffmpeg ``atempo`` chain for *rate* in ``[0.5, 3.0]``."""

    r = max(0.5, min(3.0, float(rate)))
    if abs(r - 1.0) < 0.01:
        return ''
    parts: list[str] = []
    while r > 2.0:
        parts.append('atempo=2.0')
        r /= 2.0
    while r < 0.5:
        parts.append('atempo=0.5')
        r *= 2.0
    parts.append(f'atempo={r:.4f}')
    return ','.join(parts)


def _is_direct_mp3_source(target: str, is_url: bool) -> bool:
    if is_url:
        parsed = urlparse(target)
        host = parsed.netloc.lower()
        if 'googlevideo.com' in host:
            return False
        qs = parse_qs(parsed.query)
        mimes = [m.lower() for m in qs.get('mime', [])]
        if any(m and m != 'audio/mpeg' for m in mimes):
            return False
        parsed_path = parsed.path.lower()
        for ext in _NON_MP3_EXTS:
            if parsed_path.endswith(ext):
                return False
        return True
    return Path(target).suffix.lower() == '.mp3'


# ── Backend runners ──────────────────────────────────────────────────────


class BaseRunner:
    """Common interface for a single active playback subprocess/pipeline."""

    def __init__(
        self,
        *,
        on_progress: Callable[[float, Optional[float]], None],
        on_playing: Callable[[], None],
        on_eof: Callable[[], None],
        on_error: Callable[[str], None],
    ) -> None:
        self._on_progress = on_progress
        self._on_playing = on_playing
        self._on_eof = on_eof
        self._on_error = on_error
        self._stopped = threading.Event()

    def start(
        self,
        target: str,
        *,
        is_url: bool,
        start_pos: float,
        volume: float,
        muted: bool,
        rate: float,
        device: str,
    ) -> None:
        raise NotImplementedError

    def set_volume(self, volume: float, muted: bool) -> bool:
        """Apply volume/mute live; return ``False`` if restart is needed."""
        del volume, muted
        return False if self._stopped.is_set() else False

    def pause(self) -> bool:
        """Pause live; return ``False`` if caller should stop & remember."""
        return False if self._stopped.is_set() else False

    def resume(self) -> bool:
        """Resume live; return ``False`` if caller should restart at pos."""
        return False if self._stopped.is_set() else False

    def seek(self, seconds: float) -> bool:
        """Seek live; return ``False`` if caller should restart at pos."""
        del seconds
        return False if self._stopped.is_set() else False

    def set_rate(self, rate: float) -> bool:
        """Change playback speed live; return ``False`` if restart needed."""
        del rate
        return False if self._stopped.is_set() else False

    def stop(self) -> None:
        self._stopped.set()


class AplayRunner(BaseRunner):
    """``ffmpeg`` -> Python PCM volume pump -> ``aplay`` (ALSA raw PCM)."""

    def __init__(
        self,
        *,
        ffmpeg_bin: str,
        aplay_bin: str,
        on_progress: Callable[[float, Optional[float]], None],
        on_playing: Callable[[], None],
        on_eof: Callable[[], None],
        on_error: Callable[[str], None],
    ) -> None:
        super().__init__(
            on_progress=on_progress,
            on_playing=on_playing,
            on_eof=on_eof,
            on_error=on_error,
        )
        self._ffmpeg_bin = ffmpeg_bin
        self._aplay_bin = aplay_bin
        self._ffmpeg: Optional[subprocess.Popen[bytes]] = None
        self._aplay: Optional[subprocess.Popen[bytes]] = None
        self._thread: Optional[threading.Thread] = None
        self._vol_lock = threading.Lock()
        self._volume = 1.0
        self._muted = False

    def build_commands(
        self,
        target: str,
        *,
        is_url: bool,
        start_pos: float,
        rate: float,
        device: str,
    ) -> tuple[list[str], list[str]]:
        ff_cmd = [self._ffmpeg_bin, '-hide_banner', '-loglevel', 'error']
        if is_url:
            ff_cmd.extend([
                '-reconnect',
                '1',
                '-reconnect_streamed',
                '1',
                '-reconnect_delay_max',
                '5',
            ])
        if start_pos > 0.05:
            ff_cmd.extend(['-ss', f'{start_pos:.3f}'])
        ff_cmd.extend(['-i', target, '-vn'])
        atempo = _atempo_filter(rate)
        if atempo:
            ff_cmd.extend(['-af', atempo])
        ff_cmd.extend([
            '-f',
            's16le',
            '-ac',
            str(PCM_CHANNELS),
            '-ar',
            str(PCM_SAMPLE_RATE),
            'pipe:1',
        ])

        ap_cmd = [
            self._aplay_bin,
            '-q',
            '-t',
            'raw',
            '-f',
            'S16_LE',
            '-c',
            str(PCM_CHANNELS),
            '-r',
            str(PCM_SAMPLE_RATE),
            f'--buffer-time={ALSA_BUFFER_US}',
            f'--period-time={ALSA_PERIOD_US}',
        ]
        clean_dev = sanitize_device(device)
        if clean_dev and clean_dev != DEFAULT_DEVICE:
            ap_cmd.extend(['-D', clean_dev])
        return ff_cmd, ap_cmd

    def start(
        self,
        target: str,
        *,
        is_url: bool,
        start_pos: float,
        volume: float,
        muted: bool,
        rate: float,
        device: str,
    ) -> None:
        with self._vol_lock:
            self._volume = max(0.0, min(1.0, float(volume)))
            self._muted = bool(muted)
        ff_cmd, ap_cmd = self.build_commands(
            target,
            is_url=is_url,
            start_pos=start_pos,
            rate=rate,
            device=device,
        )
        self._ffmpeg = subprocess.Popen(
            ff_cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            self._aplay = subprocess.Popen(
                ap_cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
        except Exception:
            _terminate_proc(self._ffmpeg)
            self._ffmpeg = None
            raise

        self._thread = threading.Thread(
            target=self._pump,
            args=(start_pos, rate),
            name='downtify-aplay-pump',
            daemon=True,
        )
        self._thread.start()

    def _effective_gain(self) -> float:
        with self._vol_lock:
            return 0.0 if self._muted else perceptual_gain(self._volume)

    def _pump(self, start_pos: float, rate: float) -> None:
        ff = self._ffmpeg
        ap = self._aplay
        if ff is None or ap is None or ff.stdout is None or ap.stdin is None:
            return
        bytes_written = 0
        started_audio = False
        last_report = 0.0
        try:
            while not self._stopped.is_set():
                chunk = ff.stdout.read(PCM_CHUNK_BYTES)
                if not chunk:
                    break
                if not started_audio:
                    started_audio = True
                    self._on_playing()
                out = scale_pcm_s16le(chunk, self._effective_gain())
                try:
                    ap.stdin.write(out)
                except (BrokenPipeError, OSError):
                    break
                bytes_written += len(out)
                now = time.monotonic()
                if now - last_report >= 0.25:
                    last_report = now
                    pos = start_pos + (
                        (bytes_written / PCM_BYTES_PER_SECOND) * rate
                    )
                    self._on_progress(pos, None)
        except Exception as exc:
            if not self._stopped.is_set():
                self._on_error(str(exc))
                return
        finally:
            with contextlib.suppress(Exception):
                ap.stdin.close()

        if self._stopped.is_set():
            return

        ff_err = ''
        ap_err = ''
        with contextlib.suppress(Exception):
            ff.wait(timeout=3.0)
            if ff.stderr is not None:
                ff_err = ff.stderr.read().decode('utf-8', errors='replace')
        with contextlib.suppress(Exception):
            ap.wait(timeout=5.0)
            if ap.stderr is not None:
                ap_err = ap.stderr.read().decode('utf-8', errors='replace')

        if self._stopped.is_set():
            return
        if not started_audio and (
            (ff.returncode and ff.returncode != 0)
            or (ap.returncode and ap.returncode != 0)
        ):
            msg = (ap_err or ff_err).strip() or 'ALSA playback failed'
            self._on_error(msg)
            return
        self._on_eof()

    def set_volume(self, volume: float, muted: bool) -> bool:
        with self._vol_lock:
            self._volume = max(0.0, min(1.0, float(volume)))
            self._muted = bool(muted)
        return True

    def stop(self) -> None:
        self._stopped.set()
        _terminate_proc(self._ffmpeg)
        _terminate_proc(self._aplay)
        self._ffmpeg = None
        self._aplay = None


class Mpg123Runner(BaseRunner):
    """Native ``mpg123 -o alsa`` runner (remote mode for MP3, pipe for rest)."""

    def __init__(
        self,
        *,
        mpg123_bin: str,
        ffmpeg_bin: Optional[str],
        on_progress: Callable[[float, Optional[float]], None],
        on_playing: Callable[[], None],
        on_eof: Callable[[], None],
        on_error: Callable[[str], None],
    ) -> None:
        super().__init__(
            on_progress=on_progress,
            on_playing=on_playing,
            on_eof=on_eof,
            on_error=on_error,
        )
        self._mpg123_bin = mpg123_bin
        self._ffmpeg_bin = ffmpeg_bin
        self._proc: Optional[subprocess.Popen[Any]] = None
        self._ffmpeg: Optional[subprocess.Popen[bytes]] = None
        self._thread: Optional[threading.Thread] = None
        self._cmd_lock = threading.Lock()
        self._remote_mode = False
        self._paused = False
        self._target = ''
        self._is_url = False
        self._start_pos = 0.0
        self._volume = 1.0
        self._muted = False
        self._rate = 1.0
        self._device = DEFAULT_DEVICE
        self._fallback_attempted = False

    def build_remote_command(self, device: str) -> list[str]:
        cmd = [self._mpg123_bin, '-R', '-b', '0', '-o', 'alsa']
        clean_dev = sanitize_device(device)
        if clean_dev and clean_dev != DEFAULT_DEVICE:
            cmd.extend(['-a', clean_dev])
        return cmd

    def build_pipe_commands(
        self,
        target: str,
        *,
        start_pos: float,
        volume: float,
        muted: bool,
        rate: float,
        device: str,
    ) -> tuple[list[str], list[str]]:
        if not self._ffmpeg_bin:
            raise RuntimeError(
                'ffmpeg is required to play non-MP3 audio via mpg123'
            )
        ff_cmd = [self._ffmpeg_bin, '-hide_banner', '-loglevel', 'error']
        if target.startswith(('http://', 'https://')):
            ff_cmd.extend([
                '-reconnect',
                '1',
                '-reconnect_streamed',
                '1',
                '-reconnect_delay_max',
                '5',
            ])
        if start_pos > 0.05:
            ff_cmd.extend(['-ss', f'{start_pos:.3f}'])
        ff_cmd.extend(['-i', target, '-vn'])
        filters: list[str] = []
        atempo = _atempo_filter(rate)
        if atempo:
            filters.append(atempo)
        gain = 0.0 if muted else perceptual_gain(volume)
        if gain < 0.999:
            filters.append(f'volume={gain:.4f}')
        if filters:
            ff_cmd.extend(['-af', ','.join(filters)])
        ff_cmd.extend(['-f', 'mp3', '-b:a', '320k', 'pipe:1'])

        mp_cmd = [self._mpg123_bin, '-q', '-o', 'alsa']
        clean_dev = sanitize_device(device)
        if clean_dev and clean_dev != DEFAULT_DEVICE:
            mp_cmd.extend(['-a', clean_dev])
        mp_cmd.append('-')
        return ff_cmd, mp_cmd

    def start(
        self,
        target: str,
        *,
        is_url: bool,
        start_pos: float,
        volume: float,
        muted: bool,
        rate: float,
        device: str,
    ) -> None:
        self._target = target
        self._is_url = is_url
        self._start_pos = max(0.0, float(start_pos))
        self._volume = max(0.0, min(1.0, float(volume)))
        self._muted = bool(muted)
        self._rate = float(rate)
        self._device = sanitize_device(device)
        self._paused = False

        use_remote = (
            _is_direct_mp3_source(target, is_url)
            and abs(self._rate - 1.0) < 0.01
        )
        if use_remote:
            self._start_remote()
        else:
            self._start_pipe()

    def _send_remote(self, line: str) -> bool:
        with self._cmd_lock:
            proc = self._proc
            if proc is None or proc.stdin is None or proc.poll() is not None:
                return False
            try:
                proc.stdin.write(f'{line}\n')
                proc.stdin.flush()
                return True
            except OSError:
                return False

    def _start_remote(self) -> None:
        self._remote_mode = True
        cmd = self.build_remote_command(self._device)
        self._proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        vol_pct = 0.0 if self._muted else perceptual_gain(self._volume) * 100.0
        self._send_remote(f'VOLUME {vol_pct:.1f}')
        self._send_remote(f'LOAD {self._target}')
        if self._start_pos > 0.5 and not self._is_url:
            self._send_remote(f'JUMP {self._start_pos:.2f}s')
        self._thread = threading.Thread(
            target=self._read_remote,
            name='downtify-mpg123-remote',
            daemon=True,
        )
        self._thread.start()

    def _read_remote(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        started = False
        last_report = 0.0
        for raw_line in proc.stdout:
            if self._stopped.is_set():
                return
            line = raw_line.strip()
            if not line:
                continue
            if line.startswith('@F '):
                parts = line.split()
                if len(parts) >= 5:
                    with contextlib.suppress(ValueError):
                        sec = float(parts[3])
                        left = float(parts[4])
                        if not started:
                            started = True
                            self._on_playing()
                        now = time.monotonic()
                        if now - last_report >= 0.25:
                            last_report = now
                            dur = sec + left if left > 0 else None
                            self._on_progress(sec, dur)
            elif line.startswith('@P '):
                parts = line.split()
                state_code = parts[1] if len(parts) > 1 else ''
                if state_code == '2':
                    if not started:
                        started = True
                    self._paused = False
                    self._on_playing()
                elif state_code == '1':
                    self._paused = True
                elif state_code == '0' and started:
                    self._on_eof()
                    return
            elif line.startswith('@E '):
                err = line[3:].strip() or 'mpg123 playback error'
                if (
                    not started
                    and not self._fallback_attempted
                    and self._ffmpeg_bin
                ):
                    self._fallback_attempted = True
                    logger.info(
                        'mpg123 remote failed ({}); retrying via ffmpeg pipe',
                        err,
                    )
                    _terminate_proc(self._proc)
                    self._proc = None
                    try:
                        self._start_pipe()
                    except Exception as pipe_exc:
                        self._on_error(str(pipe_exc))
                    return
                self._on_error(err)
                return

        if not self._stopped.is_set():
            if started:
                self._on_eof()
            else:
                self._on_error('mpg123 exited before starting playback')

    def _start_pipe(self) -> None:
        self._remote_mode = False
        ff_cmd, mp_cmd = self.build_pipe_commands(
            self._target,
            start_pos=self._start_pos,
            volume=self._volume,
            muted=self._muted,
            rate=self._rate,
            device=self._device,
        )
        self._ffmpeg = subprocess.Popen(
            ff_cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            self._proc = subprocess.Popen(
                mp_cmd,
                stdin=self._ffmpeg.stdout,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            if self._ffmpeg.stdout is not None:
                self._ffmpeg.stdout.close()
        except Exception:
            _terminate_proc(self._ffmpeg)
            self._ffmpeg = None
            raise

        self._thread = threading.Thread(
            target=self._watch_pipe,
            name='downtify-mpg123-pipe',
            daemon=True,
        )
        self._thread.start()

    def _watch_pipe(self) -> None:
        proc = self._proc
        ff = self._ffmpeg
        if proc is None or ff is None:
            return
        began = time.monotonic()
        self._on_playing()
        while not self._stopped.is_set():
            if proc.poll() is not None:
                break
            elapsed = (time.monotonic() - began) * self._rate
            self._on_progress(self._start_pos + elapsed, None)
            self._stopped.wait(0.25)

        if self._stopped.is_set():
            return

        ff_err = ''
        mp_err = ''
        with contextlib.suppress(Exception):
            ff.wait(timeout=3.0)
            if ff.stderr is not None:
                ff_err = ff.stderr.read().decode('utf-8', errors='replace')
        with contextlib.suppress(Exception):
            proc.wait(timeout=3.0)
            if proc.stderr is not None:
                mp_err = proc.stderr.read().decode('utf-8', errors='replace')

        if self._stopped.is_set():
            return
        if (proc.returncode and proc.returncode != 0) or (
            ff.returncode and ff.returncode != 0
        ):
            msg = (mp_err or ff_err).strip() or 'mpg123 ALSA playback failed'
            self._on_error(msg)
            return
        self._on_eof()

    def set_volume(self, volume: float, muted: bool) -> bool:
        self._volume = max(0.0, min(1.0, float(volume)))
        self._muted = bool(muted)
        if not self._remote_mode:
            return False
        vol_pct = 0.0 if self._muted else perceptual_gain(self._volume) * 100.0
        return self._send_remote(f'VOLUME {vol_pct:.1f}')

    def pause(self) -> bool:
        if not self._remote_mode:
            return False
        if not self._paused:
            return self._send_remote('PAUSE')
        return True

    def resume(self) -> bool:
        if not self._remote_mode:
            return False
        if self._paused:
            return self._send_remote('PAUSE')
        return True

    def seek(self, seconds: float) -> bool:
        if not self._remote_mode or self._is_url:
            return False
        return self._send_remote(f'JUMP {max(0.0, float(seconds)):.2f}s')

    def stop(self) -> None:
        self._stopped.set()
        if self._remote_mode:
            self._send_remote('QUIT')
        _terminate_proc(self._ffmpeg)
        _terminate_proc(self._proc)
        self._ffmpeg = None
        self._proc = None


class MpvRunner(BaseRunner):
    """``mpv --no-video --ao=alsa`` with UNIX JSON IPC socket."""

    def __init__(
        self,
        *,
        mpv_bin: str,
        on_progress: Callable[[float, Optional[float]], None],
        on_playing: Callable[[], None],
        on_eof: Callable[[], None],
        on_error: Callable[[str], None],
    ) -> None:
        super().__init__(
            on_progress=on_progress,
            on_playing=on_playing,
            on_eof=on_eof,
            on_error=on_error,
        )
        self._mpv_bin = mpv_bin
        self._proc: Optional[subprocess.Popen[bytes]] = None
        self._sock: Optional[socket.socket] = None
        self._sock_path: Optional[Path] = None
        self._sock_lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None

    def build_command(
        self,
        target: str,
        *,
        start_pos: float,
        volume: float,
        muted: bool,
        rate: float,
        device: str,
        ipc_path: str,
    ) -> list[str]:
        cmd = [
            self._mpv_bin,
            '--no-video',
            '--no-terminal',
            '--ao=alsa',
            f'--volume={round(perceptual_gain(volume) * 100.0, 1)}',
            f'--mute={"yes" if muted else "no"}',
            f'--speed={max(0.5, min(3.0, rate)):.2f}',
            f'--input-ipc-server={ipc_path}',
        ]
        clean_dev = sanitize_device(device)
        if clean_dev and clean_dev != DEFAULT_DEVICE:
            cmd.append(f'--audio-device=alsa/{clean_dev}')
        if start_pos > 0.05:
            cmd.append(f'--start={start_pos:.3f}')
        cmd.append(target)
        return cmd

    def start(
        self,
        target: str,
        *,
        is_url: bool,
        start_pos: float,
        volume: float,
        muted: bool,
        rate: float,
        device: str,
    ) -> None:
        del is_url
        tmp_dir = Path(tempfile.gettempdir())
        self._sock_path = tmp_dir / (
            f'downtify-mpv-{os.getpid()}-{int(time.time_ns())}.sock'
        )
        cmd = self.build_command(
            target,
            start_pos=start_pos,
            volume=volume,
            muted=muted,
            rate=rate,
            device=device,
            ipc_path=str(self._sock_path),
        )
        self._proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        self._thread = threading.Thread(
            target=self._watch,
            name='downtify-mpv-ipc',
            daemon=True,
        )
        self._thread.start()

    def _connect_ipc(self) -> Optional[socket.socket]:
        if self._sock_path is None or not hasattr(socket, 'AF_UNIX'):
            return None
        deadline = time.monotonic() + 5.0
        while not self._stopped.is_set() and time.monotonic() < deadline:
            if self._proc is not None and self._proc.poll() is not None:
                return None
            if self._sock_path.exists():
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                try:
                    sock.settimeout(0.5)
                    sock.connect(str(self._sock_path))
                    return sock
                except OSError:
                    sock.close()
            time.sleep(0.05)
        return None

    def _send_ipc(self, payload: dict[str, Any]) -> bool:
        with self._sock_lock:
            sock = self._sock
            if sock is None:
                return False
            try:
                sock.sendall((json.dumps(payload) + '\n').encode('utf-8'))
                return True
            except OSError:
                return False

    def _handle_ipc_message(
        self,
        raw: bytes,
        ipc_state: dict[str, Any],
    ) -> None:
        try:
            msg = json.loads(raw.decode('utf-8', 'replace'))
        except ValueError:
            return
        event = msg.get('event')
        if event == 'playback-restart':
            if not ipc_state['started']:
                ipc_state['started'] = True
                self._on_playing()
            return
        if event != 'property-change':
            return
        name = msg.get('name')
        val = msg.get('data')
        if not isinstance(val, (int, float)):
            return
        if name == 'duration':
            ipc_state['dur'] = float(val)
            return
        if name == 'time-pos':
            if not ipc_state['started']:
                ipc_state['started'] = True
                self._on_playing()
            now = time.monotonic()
            if now - ipc_state['last_report'] >= 0.25:
                ipc_state['last_report'] = now
                self._on_progress(float(val), ipc_state['dur'])

    def _pump_ipc(
        self, sock: socket.socket, proc: subprocess.Popen[bytes]
    ) -> None:
        self._send_ipc({'command': ['observe_property', 1, 'time-pos']})
        self._send_ipc({'command': ['observe_property', 2, 'duration']})
        buf = b''
        ipc_state: dict[str, Any] = {
            'started': False,
            'dur': None,
            'last_report': 0.0,
        }
        while not self._stopped.is_set() and proc.poll() is None:
            try:
                chunk = sock.recv(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            if not chunk:
                break
            buf += chunk
            while b'\n' in buf:
                raw, buf = buf.split(b'\n', 1)
                self._handle_ipc_message(raw, ipc_state)

    def _watch(self) -> None:
        proc = self._proc
        if proc is None:
            return
        sock = self._connect_ipc()
        with self._sock_lock:
            self._sock = sock
        if sock is not None:
            self._pump_ipc(sock, proc)
        else:
            self._on_playing()
            while not self._stopped.is_set() and proc.poll() is None:
                self._stopped.wait(0.25)

        if self._stopped.is_set():
            return
        err = ''
        with contextlib.suppress(Exception):
            proc.wait(timeout=3.0)
            if proc.stderr is not None:
                err = proc.stderr.read().decode('utf-8', errors='replace')
        if self._stopped.is_set():
            return
        if proc.returncode and proc.returncode != 0:
            self._on_error(err.strip() or 'mpv ALSA playback failed')
            return
        self._on_eof()

    def set_volume(self, volume: float, muted: bool) -> bool:
        ok1 = self._send_ipc({
            'command': [
                'set_property',
                'volume',
                round(perceptual_gain(volume) * 100.0, 1),
            ]
        })
        ok2 = self._send_ipc({
            'command': ['set_property', 'mute', bool(muted)]
        })
        return ok1 and ok2

    def pause(self) -> bool:
        return self._send_ipc({'command': ['set_property', 'pause', True]})

    def resume(self) -> bool:
        return self._send_ipc({'command': ['set_property', 'pause', False]})

    def seek(self, seconds: float) -> bool:
        return self._send_ipc({
            'command': ['seek', max(0.0, float(seconds)), 'absolute']
        })

    def set_rate(self, rate: float) -> bool:
        return self._send_ipc({
            'command': ['set_property', 'speed', max(0.5, min(3.0, rate))]
        })

    def stop(self) -> None:
        self._stopped.set()
        with self._sock_lock:
            if self._sock is not None:
                with contextlib.suppress(OSError):
                    self._sock.close()
                self._sock = None
        _terminate_proc(self._proc)
        self._proc = None
        if self._sock_path is not None:
            with contextlib.suppress(OSError):
                self._sock_path.unlink()
            self._sock_path = None


# ── Player controller ────────────────────────────────────────────────────

LibraryResolver = Callable[[str], Optional[Path]]
StreamResolver = Callable[[str, float], Awaitable[Path | str]]
SettingsProvider = Callable[[], dict[str, Any]]
BroadcastFn = Callable[[dict[str, Any]], Awaitable[None]]
RunnerFactory = Callable[
    [
        str,
        Callable[[float, Optional[float]], None],
        Callable[[], None],
        Callable[[], None],
        Callable[[str], None],
    ],
    BaseRunner,
]


def _default_runner_factory(
    backend_name: str,
    on_progress: Callable[[float, Optional[float]], None],
    on_playing: Callable[[], None],
    on_eof: Callable[[], None],
    on_error: Callable[[str], None],
) -> BaseRunner:
    bins = detect_backends()
    if backend_name == 'mpv' and bins.get('mpv'):
        return MpvRunner(
            mpv_bin=bins['mpv'] or 'mpv',
            on_progress=on_progress,
            on_playing=on_playing,
            on_eof=on_eof,
            on_error=on_error,
        )
    if backend_name == 'aplay' and bins.get('aplay') and bins.get('ffmpeg'):
        return AplayRunner(
            ffmpeg_bin=bins['ffmpeg'] or 'ffmpeg',
            aplay_bin=bins['aplay'] or 'aplay',
            on_progress=on_progress,
            on_playing=on_playing,
            on_eof=on_eof,
            on_error=on_error,
        )
    if backend_name == 'mpg123' and bins.get('mpg123'):
        return Mpg123Runner(
            mpg123_bin=bins['mpg123'] or 'mpg123',
            ffmpeg_bin=bins.get('ffmpeg'),
            on_progress=on_progress,
            on_playing=on_playing,
            on_eof=on_eof,
            on_error=on_error,
        )
    raise RuntimeError(
        f'Local audio backend {backend_name!r} is not installed on this host'
    )


def listen_threshold(duration: float) -> float:
    """Seconds a track must play before it counts as a listen."""

    if not (duration >= LISTEN_MIN_DURATION):
        return float('inf')
    return min(duration / 2.0, LISTEN_MAX_SECONDS)


def _clean_track(raw: Any) -> Optional[dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    file_path = str(raw.get('file') or '').strip()
    url = str(raw.get('url') or '').strip()
    video_id = str(raw.get('video_id') or '').strip()
    if not file_path and not url and not video_id:
        return None
    track: dict[str, Any] = {
        'file': file_path,
        'title': str(raw.get('title') or raw.get('name') or '').strip()
        or 'Unknown track',
        'artist': str(raw.get('artist') or '').strip(),
        'album': str(raw.get('album') or '').strip(),
        'albumArtist': str(
            raw.get('albumArtist') or raw.get('album_artist') or ''
        ).strip(),
        'genre': str(raw.get('genre') or '').strip(),
        'duration': float(raw.get('duration') or 0),
        'cover': str(raw.get('cover') or '').strip(),
        'hasCover': bool(raw.get('hasCover', raw.get('has_cover', False))),
        'url': url,
        'format': str(raw.get('format') or '').strip(),
        'size': int(raw.get('size') or 0),
        'explicit': bool(raw.get('explicit', False)),
        'stream': bool(raw.get('stream', False)),
        'video_id': video_id,
        'isPodcast': bool(raw.get('isPodcast', False)),
        'isPreview': bool(raw.get('isPreview', False)),
        'isLiveStream': bool(raw.get('isLiveStream', False)),
    }
    if raw.get('podcastEpisodeId') is not None:
        track['podcastEpisodeId'] = raw['podcastEpisodeId']
    if isinstance(raw.get('artists'), list):
        track['artists'] = [str(a) for a in raw['artists'] if a]
    return track


class LocalAudioPlayer:
    """Server-side playback queue and Linux ALSA process controller."""

    def __init__(
        self,
        *,
        resolve_library: LibraryResolver,
        resolve_stream: StreamResolver,
        get_settings: SettingsProvider,
        broadcast: Optional[BroadcastFn] = None,
        runner_factory: Optional[RunnerFactory] = None,
        state_path: Optional[Path] = None,
        on_listen: Optional[
            Callable[[dict[str, Any], int, str], Awaitable[None]]
        ] = None,
    ) -> None:
        self._resolve_library = resolve_library
        self._resolve_stream = resolve_stream
        self._get_settings = get_settings
        self._broadcast = broadcast
        self._runner_factory = runner_factory or _default_runner_factory
        self._state_path = state_path
        self._on_listen = on_listen

        self._lock = asyncio.Lock()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._runner: Optional[BaseRunner] = None
        self._generation = 0

        self.playlist: list[dict[str, Any]] = []
        self.current_index: int = -1
        self.context: Optional[dict[str, Any]] = None
        self.is_playing: bool = False
        self.is_buffering: bool = False
        self.current_time: float = 0.0
        self.duration: float = 0.0
        self.volume: float = 0.85
        self.is_muted: bool = False
        self._owner_user_id: int = 0
        self._listen_play_id: str = ''
        self._listen_played: float = 0.0
        self._listen_last_pos: float = 0.0
        self._listen_counted: bool = False
        self._load_persisted_state()
        self.playback_rate: float = 1.0
        self.repeat_mode: str = 'off'  # 'off' | 'all' | 'one'
        self.shuffle: bool = False
        self._shuffle_order: list[int] = []
        self._shuffle_pos: int = 0
        self.error: str = ''
        self._active_target: str = ''
        self._active_is_url: bool = False
        self._active_backend: str = ''
        self._last_broadcast: float = 0.0

    def _load_persisted_state(self) -> None:
        if self._state_path is None or not self._state_path.is_file():
            return
        try:
            raw = json.loads(self._state_path.read_text(encoding='utf-8'))
        except Exception:
            return
        if not isinstance(raw, dict):
            return
        if isinstance(raw.get('volume'), (int, float)):
            self.volume = max(0.0, min(1.0, float(raw['volume'])))
        if isinstance(raw.get('is_muted'), bool):
            self.is_muted = raw['is_muted']

    def _save_persisted_state(self) -> None:
        if self._state_path is None:
            return
        payload = json.dumps({
            'volume': round(self.volume, 4),
            'is_muted': self.is_muted,
        })
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._state_path.with_suffix('.tmp')
            tmp.write_text(payload, encoding='utf-8')
            tmp.replace(self._state_path)
        except OSError:
            logger.opt(exception=True).debug(
                'Could not persist local player volume'
            )

    def set_active_user(self, user_id: int) -> None:
        """Remember which account controls server playback for Stats."""

        if user_id > 0:
            self._owner_user_id = int(user_id)

    def _reset_listen_locked(self, start_pos: float = 0.0) -> None:
        self._listen_play_id = f'local-{uuid.uuid4().hex[:24]}'
        self._listen_played = 0.0
        self._listen_last_pos = max(0.0, float(start_pos))
        self._listen_counted = False

    def _maybe_record_listen_locked(self) -> None:
        if (
            self._listen_counted
            or self._on_listen is None
            or self._owner_user_id <= 0
            or not (0 <= self.current_index < len(self.playlist))
        ):
            return
        track = self.playlist[self.current_index]
        dur = self.duration or float(track.get('duration') or 0)
        if self._listen_played < listen_threshold(dur):
            return
        self._listen_counted = True
        snapshot = {**track, 'duration': dur}
        self._schedule(
            self._emit_listen(
                snapshot, self._owner_user_id, self._listen_play_id
            )
        )

    async def _emit_listen(
        self, track: dict[str, Any], user_id: int, play_id: str
    ) -> None:
        if self._on_listen is None:
            return
        try:
            await self._on_listen(track, user_id, play_id)
        except Exception:
            logger.opt(exception=True).debug(
                'Local player listen recording failed'
            )

    def config(self) -> dict[str, Any]:
        return effective_local_audio_settings(self._get_settings())

    def capabilities(self) -> dict[str, Any]:
        cfg = self.config()
        info = detect_local_audio(cfg['backend'])
        info['enabled'] = cfg['enabled']
        info['default_output'] = cfg['default_output']
        info['configured_backend'] = cfg['backend']
        info['device'] = cfg['device']
        info['speaker_configured'] = ha_configured(cfg)
        return info

    def snapshot(self, *, include_devices: bool = False) -> dict[str, Any]:
        cfg = self.config()
        caps = detect_local_audio(cfg['backend'])
        state_dict: dict[str, Any] = {
            'available': caps['available'],
            'enabled': cfg['enabled'],
            'default_output': cfg['default_output'],
            'speaker_configured': ha_configured(cfg),
            'platform': caps['platform'],
            'has_snd_device': caps['has_snd_device'],
            'backends': caps['backends'],
            'configured_backend': cfg['backend'],
            'backend': self._active_backend or caps['resolved_backend'],
            'device': cfg['device'],
            'is_playing': self.is_playing,
            'is_buffering': self.is_buffering,
            'current_time': round(self.current_time, 2),
            'duration': round(self.duration, 2),
            'volume': round(self.volume, 3),
            'is_muted': self.is_muted,
            'playback_rate': self.playback_rate,
            'repeat_mode': self.repeat_mode,
            'shuffle': self.shuffle,
            'current_index': self.current_index,
            'playlist': self.playlist,
            'context': self.context,
            'error': self.error,
        }
        if include_devices:
            state_dict['devices'] = caps['devices']
        return state_dict

    async def _emit(self, *, force: bool = True) -> None:
        if self._broadcast is None:
            return
        now = time.monotonic()
        if not force and now - self._last_broadcast < 0.8:
            return
        self._last_broadcast = now
        try:
            await self._broadcast({
                'type': 'local_player_state',
                'state': self.snapshot(),
            })
        except Exception:
            logger.opt(exception=True).debug('Local player broadcast failed')

    def _schedule(self, coro: Any) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            if hasattr(coro, 'close'):
                coro.close()
            return
        loop.call_soon_threadsafe(asyncio.ensure_future, coro)

    def _build_shuffle_order(self) -> None:
        indices = list(range(len(self.playlist)))
        random.shuffle(indices)
        if 0 <= self.current_index < len(self.playlist):
            with contextlib.suppress(ValueError):
                indices.remove(self.current_index)
            indices.insert(0, self.current_index)
        self._shuffle_order = indices
        self._shuffle_pos = 0

    def _next_index(self) -> int:
        if not self.playlist:
            return -1
        if self.shuffle:
            if len(self._shuffle_order) != len(self.playlist):
                self._build_shuffle_order()
            nxt = self._shuffle_pos + 1
            if nxt >= len(self._shuffle_order):
                return (
                    self._shuffle_order[0]
                    if self.repeat_mode == 'all' and self._shuffle_order
                    else -1
                )
            return self._shuffle_order[nxt]
        idx = self.current_index + 1
        if idx >= len(self.playlist):
            return 0 if self.repeat_mode == 'all' else -1
        return idx

    def _prev_index(self) -> int:
        if not self.playlist:
            return -1
        if self.shuffle:
            if len(self._shuffle_order) != len(self.playlist):
                self._build_shuffle_order()
            if not self._shuffle_order:
                return -1
            prev_pos = (self._shuffle_pos - 1) % len(self._shuffle_order)
            return self._shuffle_order[prev_pos]
        idx = self.current_index - 1
        if idx < 0:
            return len(self.playlist) - 1 if self.repeat_mode == 'all' else 0
        return idx

    def _stop_runner(self) -> None:
        self._generation += 1
        runner = self._runner
        self._runner = None
        if runner is not None:
            runner.stop()

    async def _resolve_track_source(
        self, track: dict[str, Any]
    ) -> tuple[str, bool, float]:
        """Return ``(path_or_url, is_url, probed_duration)`` for *track*."""

        file_path = str(track.get('file') or '').strip()
        if file_path:
            resolved = await asyncio.to_thread(
                self._resolve_library, file_path
            )
            if resolved is None:
                raise FileNotFoundError(f'Library file not found: {file_path}')
            dur = float(track.get('duration') or 0) or await asyncio.to_thread(
                _probe_duration, resolved
            )
            return str(resolved), False, dur

        if track.get('stream') and track.get('video_id'):
            vid = str(track['video_id']).strip()
            resolved_stream = await self._resolve_stream(
                vid, float(track.get('duration') or 0)
            )
            if isinstance(resolved_stream, Path):
                dur = float(
                    track.get('duration') or 0
                ) or await asyncio.to_thread(_probe_duration, resolved_stream)
                return str(resolved_stream), False, dur
            valid = validate_stream_url(str(resolved_stream))
            return valid, True, float(track.get('duration') or 0)

        raw_url = str(track.get('url') or '').strip()
        if raw_url.startswith('/downloads/'):
            rel = unquote(raw_url[len('/downloads/') :])
            resolved = await asyncio.to_thread(self._resolve_library, rel)
            if resolved is None:
                raise FileNotFoundError(f'Library file not found: {rel}')
            dur = float(track.get('duration') or 0) or await asyncio.to_thread(
                _probe_duration, resolved
            )
            return str(resolved), False, dur

        if raw_url.startswith('/media/'):
            rel = unquote(raw_url[len('/media/') :])
            resolved = await asyncio.to_thread(self._resolve_library, rel)
            if resolved is None:
                raise FileNotFoundError(f'Library file not found: {rel}')
            dur = float(track.get('duration') or 0) or await asyncio.to_thread(
                _probe_duration, resolved
            )
            return str(resolved), False, dur

        if raw_url.startswith('/api/stream/file'):
            qs = parse_qs(urlparse(raw_url).query)
            vid = (qs.get('video_id') or [''])[0].strip()
            if vid:
                resolved_stream = await self._resolve_stream(
                    vid, float(track.get('duration') or 0)
                )
                if isinstance(resolved_stream, Path):
                    dur = float(
                        track.get('duration') or 0
                    ) or await asyncio.to_thread(
                        _probe_duration, resolved_stream
                    )
                    return str(resolved_stream), False, dur
                valid = validate_stream_url(str(resolved_stream))
                return valid, True, float(track.get('duration') or 0)

        valid = validate_stream_url(raw_url)
        return valid, True, float(track.get('duration') or 0)

    def _start_runner_locked(
        self, target: str, *, is_url: bool, start_pos: float
    ) -> None:
        cfg = self.config()
        if not cfg['enabled']:
            raise RuntimeError(
                'Local audio output is disabled in server settings'
            )
        backend_name = resolve_backend_name(cfg['backend'])
        if backend_name is None:
            raise RuntimeError(
                'No Linux local audio backend found. Install mpg123, '
                'alsa-utils (aplay + ffmpeg), or mpv on the server.'
            )
        self._stop_runner()
        gen = self._generation
        self._active_target = target
        self._active_is_url = is_url
        self._active_backend = backend_name

        def on_progress(pos: float, dur: Optional[float]) -> None:
            self._schedule(self._handle_progress(gen, pos, dur))

        def on_playing() -> None:
            self._schedule(self._handle_playing(gen))

        def on_eof() -> None:
            self._schedule(self._handle_eof(gen))

        def on_error(message: str) -> None:
            self._schedule(self._handle_error(gen, message))

        runner = self._runner_factory(
            backend_name, on_progress, on_playing, on_eof, on_error
        )
        self._runner = runner
        runner.start(
            target,
            is_url=is_url,
            start_pos=max(0.0, start_pos),
            volume=self.volume,
            muted=self.is_muted,
            rate=self.playback_rate,
            device=cfg['device'],
        )
        logger.info(
            'Local audio started ({} on ALSA device {!r}): {}',
            backend_name,
            cfg['device'],
            target if not is_url else urlparse(target).netloc,
        )
        if cfg.get('ha_auto_power_on') and ha_configured(cfg):
            self._schedule(self._auto_power_on_speaker(cfg))

    async def _auto_power_on_speaker(self, cfg: dict[str, Any]) -> None:
        try:
            result = await asyncio.to_thread(set_speaker_state, cfg, 'on')
        except Exception:
            logger.opt(exception=True).debug(
                'Home Assistant speaker auto power-on failed'
            )
            return
        if result.get('error'):
            logger.debug(
                'Home Assistant speaker auto power-on: {}', result['error']
            )
        if self._broadcast is not None:
            try:
                await self._broadcast({
                    'type': 'local_player_speaker',
                    'speaker': result,
                })
            except Exception:
                logger.opt(exception=True).debug(
                    'Speaker state broadcast failed'
                )

    async def _handle_progress(
        self, gen: int, pos: float, dur: Optional[float]
    ) -> None:
        async with self._lock:
            if gen != self._generation or not self.is_playing:
                return
            clamped_pos = max(0.0, pos)
            step = clamped_pos - self._listen_last_pos
            if 0 < step <= _LISTEN_MAX_TICK:
                self._listen_played += step
            self._listen_last_pos = clamped_pos
            self.current_time = clamped_pos
            if dur is not None and dur > 0:
                self.duration = dur
            self._maybe_record_listen_locked()
        await self._emit(force=False)

    async def _handle_playing(self, gen: int) -> None:
        async with self._lock:
            if gen != self._generation:
                return
            self.is_buffering = False
            self.is_playing = True
            self.error = ''
        await self._emit(force=True)

    async def _handle_error(self, gen: int, message: str) -> None:
        async with self._lock:
            if gen != self._generation:
                return
            logger.warning('Local audio playback error: {}', message)
            self._runner = None
            self.is_buffering = False
            self.is_playing = False
            self.error = message or 'unplayable'
        await self._emit(force=True)

    async def _handle_eof(self, gen: int) -> None:
        async with self._lock:
            if gen != self._generation:
                return
            self._runner = None
            if self.repeat_mode == 'one' and 0 <= self.current_index < len(
                self.playlist
            ):
                self.current_time = 0.0
                await self._play_index_locked(self.current_index, position=0.0)
                return
            nxt = self._next_index()
            if nxt < 0:
                self.is_playing = False
                self.is_buffering = False
                self.current_time = self.duration
                await self._emit(force=True)
                return
            await self._play_index_locked(nxt, position=0.0)

    async def _play_index_locked(
        self, index: int, *, position: float = 0.0
    ) -> None:
        self._loop = asyncio.get_running_loop()
        if index < 0 or index >= len(self.playlist):
            self._stop_runner()
            self.is_playing = False
            self.is_buffering = False
            await self._emit(force=True)
            return

        self.current_index = index
        if self.shuffle:
            if len(self._shuffle_order) != len(self.playlist):
                self._build_shuffle_order()
            if index in self._shuffle_order:
                self._shuffle_pos = self._shuffle_order.index(index)

        track = self.playlist[index]
        self._stop_runner()
        self.error = ''
        self.is_buffering = True
        self.is_playing = True
        self.current_time = max(0.0, float(position))
        self.duration = float(track.get('duration') or 0)
        self._reset_listen_locked(self.current_time)
        await self._emit(force=True)

        gen = self._generation
        try:
            target, is_url, dur = await self._resolve_track_source(track)
        except Exception as exc:
            if gen == self._generation:
                logger.warning('Local audio source resolution failed: {}', exc)
                self.is_buffering = False
                self.is_playing = False
                self.error = str(exc) or 'unplayable'
                await self._emit(force=True)
            return

        if gen != self._generation:
            return
        if dur > 0:
            self.duration = dur
        try:
            self._start_runner_locked(
                target, is_url=is_url, start_pos=self.current_time
            )
        except Exception as exc:
            logger.warning('Local audio failed to start: {}', exc)
            self.is_buffering = False
            self.is_playing = False
            self.error = str(exc) or 'unplayable'
        await self._emit(force=True)

    async def play(
        self,
        *,
        playlist: Optional[list[dict[str, Any]]] = None,
        index: Optional[int] = None,
        track: Optional[dict[str, Any]] = None,
        position: float = 0.0,
        shuffle: Optional[bool] = None,
        repeat: Optional[str] = None,
        context: Any = ...,
        volume: Optional[float] = None,
        muted: Optional[bool] = None,
        playback_rate: Optional[float] = None,
        autoplay: bool = True,
    ) -> dict[str, Any]:
        async with self._lock:
            self._loop = asyncio.get_running_loop()
            volume_changed = False
            if volume is not None:
                self.volume = max(0.0, min(1.0, float(volume)))
                volume_changed = True
            if muted is not None:
                self.is_muted = bool(muted)
                volume_changed = True
            if volume_changed:
                self._save_persisted_state()
            if playback_rate is not None:
                self.playback_rate = max(0.5, min(3.0, float(playback_rate)))
            if repeat in {'off', 'all', 'one'}:
                self.repeat_mode = repeat
            if shuffle is not None:
                self.shuffle = bool(shuffle)
            if context is not ...:
                self.context = context if isinstance(context, dict) else None

            if playlist is not None:
                cleaned = [
                    item
                    for item in (_clean_track(row) for row in playlist)
                    if item is not None
                ]
                self.playlist = cleaned
                if self.shuffle:
                    self.current_index = (
                        index
                        if isinstance(index, int) and 0 <= index < len(cleaned)
                        else -1
                    )
                    self._build_shuffle_order()
            elif track is not None:
                cleaned_one = _clean_track(track)
                if cleaned_one is None:
                    raise ValueError('Invalid track payload')
                self.playlist = [cleaned_one]
                index = 0
                if self.shuffle:
                    self._build_shuffle_order()

            target_idx = (
                index
                if isinstance(index, int)
                else (
                    self.current_index
                    if 0 <= self.current_index < len(self.playlist)
                    else (
                        self._shuffle_order[0]
                        if self.shuffle and self._shuffle_order
                        else (0 if self.playlist else -1)
                    )
                )
            )
            if not autoplay:
                self._stop_runner()
                self.current_index = target_idx
                self.current_time = max(0.0, float(position))
                if 0 <= target_idx < len(self.playlist):
                    self.duration = float(
                        self.playlist[target_idx].get('duration') or 0
                    )
                self.is_playing = False
                self.is_buffering = False
                await self._emit(force=True)
                return self.snapshot()

            await self._play_index_locked(target_idx, position=position)
            return self.snapshot()

    async def play_url(
        self,
        url: str,
        *,
        title: str = '',
        artist: str = '',
        cover: str = '',
    ) -> dict[str, Any]:
        """Play a direct HTTP/HTTPS audio stream on the local Linux output."""

        valid = validate_stream_url(url)
        parsed = urlparse(valid)
        label = (
            title.strip()
            or Path(unquote(parsed.path)).name
            or parsed.netloc
            or 'Audio stream'
        )
        track: dict[str, Any] = {
            'file': '',
            'title': label,
            'artist': artist.strip() or parsed.netloc,
            'album': '',
            'albumArtist': '',
            'duration': 0,
            'cover': cover.strip(),
            'hasCover': bool(cover.strip()),
            'url': valid,
            'format': 'STREAM',
            'size': 0,
            'explicit': False,
            'stream': False,
            'video_id': '',
            'isPodcast': False,
            'isLiveStream': True,
        }
        return await self.play(
            playlist=[track],
            index=0,
            position=0.0,
            context={'type': 'stream', 'title': label, 'route': None},
        )

    async def pause(self) -> dict[str, Any]:
        async with self._lock:
            if not self.is_playing:
                return self.snapshot()
            self.is_playing = False
            self.is_buffering = False
            if self._runner is not None and not self._runner.pause():
                self._stop_runner()
            await self._emit(force=True)
            return self.snapshot()

    async def resume(self) -> dict[str, Any]:
        async with self._lock:
            self._loop = asyncio.get_running_loop()
            if self.is_playing:
                return self.snapshot()
            if not self.playlist:
                return self.snapshot()
            if self.current_index < 0 or self.current_index >= len(
                self.playlist
            ):
                await self._play_index_locked(0, position=0.0)
                return self.snapshot()
            if self._runner is not None and self._runner.resume():
                self.is_playing = True
                self.error = ''
                await self._emit(force=True)
                return self.snapshot()
            await self._play_index_locked(
                self.current_index, position=self.current_time
            )
            return self.snapshot()

    async def stop(self) -> dict[str, Any]:
        async with self._lock:
            self._stop_runner()
            self.playlist = []
            self.current_index = -1
            self.current_time = 0.0
            self.duration = 0.0
            self.is_playing = False
            self.is_buffering = False
            self.context = None
            self.error = ''
            self._active_target = ''
            await self._emit(force=True)
            return self.snapshot()

    async def seek(self, position: float) -> dict[str, Any]:
        async with self._lock:
            self._loop = asyncio.get_running_loop()
            upper = self.duration if self.duration > 0 else float('inf')
            clamped = max(0.0, min(upper, float(position)))
            self.current_time = clamped
            self._listen_last_pos = clamped
            if self.is_playing:
                if self._runner is not None and self._runner.seek(clamped):
                    await self._emit(force=True)
                    return self.snapshot()
                if self._active_target:
                    try:
                        self._start_runner_locked(
                            self._active_target,
                            is_url=self._active_is_url,
                            start_pos=clamped,
                        )
                    except Exception as exc:
                        self.is_playing = False
                        self.error = str(exc)
            await self._emit(force=True)
            return self.snapshot()

    async def set_volume(
        self,
        *,
        volume: Optional[float] = None,
        muted: Optional[bool] = None,
    ) -> dict[str, Any]:
        async with self._lock:
            self._loop = asyncio.get_running_loop()
            if volume is not None:
                self.volume = max(0.0, min(1.0, float(volume)))
                if self.volume > 0 and muted is None and self.is_muted:
                    self.is_muted = False
            if muted is not None:
                self.is_muted = bool(muted)
            if volume is not None or muted is not None:
                self._save_persisted_state()
            if self.is_playing and self._runner is not None:
                handled = self._runner.set_volume(self.volume, self.is_muted)
                if not handled and self._active_target:
                    with contextlib.suppress(Exception):
                        self._start_runner_locked(
                            self._active_target,
                            is_url=self._active_is_url,
                            start_pos=self.current_time,
                        )
            await self._emit(force=True)
            return self.snapshot()

    async def set_rate(self, rate: float) -> dict[str, Any]:
        async with self._lock:
            self._loop = asyncio.get_running_loop()
            self.playback_rate = max(0.5, min(3.0, float(rate)))
            if self.is_playing and self._runner is not None:
                handled = self._runner.set_rate(self.playback_rate)
                if not handled and self._active_target:
                    with contextlib.suppress(Exception):
                        self._start_runner_locked(
                            self._active_target,
                            is_url=self._active_is_url,
                            start_pos=self.current_time,
                        )
            await self._emit(force=True)
            return self.snapshot()

    async def set_mode(
        self,
        *,
        shuffle: Optional[bool] = None,
        repeat: Optional[str] = None,
    ) -> dict[str, Any]:
        async with self._lock:
            if repeat in {'off', 'all', 'one'}:
                self.repeat_mode = repeat
            if shuffle is not None:
                self.shuffle = bool(shuffle)
                if self.shuffle:
                    self._build_shuffle_order()
            await self._emit(force=True)
            return self.snapshot()

    async def update_queue(
        self,
        playlist: list[dict[str, Any]],
        *,
        current_index: Optional[int] = None,
        context: Any = ...,
    ) -> dict[str, Any]:
        async with self._lock:
            cleaned = [
                item
                for item in (_clean_track(row) for row in playlist)
                if item is not None
            ]
            self.playlist = cleaned
            if current_index is not None:
                if -1 <= current_index < len(cleaned):
                    self.current_index = current_index
                elif cleaned:
                    self.current_index = min(
                        max(0, current_index), len(cleaned) - 1
                    )
                else:
                    self.current_index = -1
            elif self.current_index >= len(cleaned):
                self.current_index = len(cleaned) - 1
            if context is not ...:
                self.context = context if isinstance(context, dict) else None
            if self.shuffle:
                self._build_shuffle_order()
            if not cleaned:
                self._stop_runner()
                self.is_playing = False
                self.is_buffering = False
                self.current_time = 0.0
                self.duration = 0.0
            await self._emit(force=True)
            return self.snapshot()

    async def next_track(self) -> dict[str, Any]:
        async with self._lock:
            nxt = self._next_index()
            if nxt < 0:
                self._stop_runner()
                self.is_playing = False
                self.is_buffering = False
                await self._emit(force=True)
                return self.snapshot()
            await self._play_index_locked(nxt, position=0.0)
            return self.snapshot()

    async def prev_track(self) -> dict[str, Any]:
        async with self._lock:
            if self.current_time > 3.0 and 0 <= self.current_index < len(
                self.playlist
            ):
                await self._play_index_locked(self.current_index, position=0.0)
                return self.snapshot()
            prv = self._prev_index()
            if prv < 0:
                return self.snapshot()
            await self._play_index_locked(prv, position=0.0)
            return self.snapshot()

    def shutdown(self) -> None:
        """Stop any running audio subprocess synchronously on server exit."""

        self._stop_runner()
        self.is_playing = False
        self.is_buffering = False
