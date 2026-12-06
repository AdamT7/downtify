"""Home Assistant REST client for toggling a local speaker power switch.

Connects to a Home Assistant instance on the local network using a
Long-Lived Access Token so Downtify can inspect and toggle a Zigbee
(or any other HA) speaker switch directly from the player bar without
exposing the HA token to browser clients.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlparse

import requests
from loguru import logger

HA_TIMEOUT_SECONDS = 5.0
_ENTITY_ID_RE = re.compile(r'^[a-z0-9_]+\.[a-z0-9_]+$')
VALID_SPEAKER_ACTIONS = frozenset({'on', 'off', 'toggle'})
_ACTION_TO_SERVICE = {
    'on': 'turn_on',
    'off': 'turn_off',
    'toggle': 'toggle',
}


def sanitize_ha_url(value: Any) -> str:
    """Clean a Home Assistant base URL (``http(s)://host[:port]``)."""

    text = str(value or '').strip().rstrip('/')
    if not text or len(text) > 512:
        return ''
    if any(ch in text for ch in ('\r', '\n', '\x00')):
        return ''
    parsed = urlparse(text)
    if parsed.scheme.lower() not in {'http', 'https'} or not parsed.netloc:
        return ''
    return text


def sanitize_ha_entity_id(value: Any) -> str:
    """Clean a Home Assistant ``domain.object_id`` entity identifier."""

    text = str(value or '').strip().lower()
    if not text or len(text) > 128 or not _ENTITY_ID_RE.fullmatch(text):
        return ''
    return text


def sanitize_ha_token(value: Any) -> str:
    """Clean a Home Assistant Long-Lived Access Token."""

    text = str(value or '').strip()
    if not text or len(text) > 2048:
        return ''
    if any(ch in text for ch in ('\r', '\n', '\x00')):
        return ''
    return text


def ha_configured(cfg: dict[str, Any]) -> bool:
    """True when URL, token and entity id are all set and valid."""

    return bool(
        sanitize_ha_url(cfg.get('ha_url'))
        and sanitize_ha_token(cfg.get('ha_token'))
        and sanitize_ha_entity_id(cfg.get('ha_entity_id'))
    )


def _headers(token: str) -> dict[str, str]:
    return {
        'Authorization': f'Bearer {token}',
        'Content-Type': 'application/json',
    }


def _extract_state_fields(payload: Any, entity_id: str) -> tuple[str, str]:
    if not isinstance(payload, dict):
        return 'unknown', ''
    raw_state = str(payload.get('state') or 'unknown').strip().lower()
    attrs = payload.get('attributes')
    friendly = (
        str(attrs.get('friendly_name') or '').strip()
        if isinstance(attrs, dict)
        else ''
    )
    if raw_state not in {'on', 'off', 'unavailable', 'unknown'}:
        raw_state = 'unknown'
    return raw_state, friendly or entity_id


def get_speaker_state(cfg: dict[str, Any]) -> dict[str, Any]:
    """Read the current state of the configured Home Assistant speaker."""

    url = sanitize_ha_url(cfg.get('ha_url'))
    token = sanitize_ha_token(cfg.get('ha_token'))
    entity_id = sanitize_ha_entity_id(cfg.get('ha_entity_id'))
    if not (url and token and entity_id):
        return {
            'configured': False,
            'state': 'unknown',
            'entity_id': '',
            'friendly_name': '',
            'error': '',
        }
    endpoint = f'{url}/api/states/{entity_id}'
    try:
        resp = requests.get(
            endpoint,
            headers=_headers(token),
            timeout=HA_TIMEOUT_SECONDS,
        )
    except requests.RequestException as exc:
        logger.debug('Home Assistant state read failed: {}', exc)
        return {
            'configured': True,
            'state': 'unknown',
            'entity_id': entity_id,
            'friendly_name': entity_id,
            'error': f'Could not reach Home Assistant ({type(exc).__name__})',
        }
    if resp.status_code == 401:
        return {
            'configured': True,
            'state': 'unknown',
            'entity_id': entity_id,
            'friendly_name': entity_id,
            'error': 'Home Assistant rejected the access token (401)',
        }
    if resp.status_code == 404:
        return {
            'configured': True,
            'state': 'unknown',
            'entity_id': entity_id,
            'friendly_name': entity_id,
            'error': f'Entity {entity_id!r} not found in Home Assistant',
        }
    if not resp.ok:
        return {
            'configured': True,
            'state': 'unknown',
            'entity_id': entity_id,
            'friendly_name': entity_id,
            'error': f'Home Assistant returned HTTP {resp.status_code}',
        }
    try:
        data = resp.json()
    except ValueError:
        return {
            'configured': True,
            'state': 'unknown',
            'entity_id': entity_id,
            'friendly_name': entity_id,
            'error': 'Home Assistant returned invalid JSON',
        }
    st, friendly = _extract_state_fields(data, entity_id)
    return {
        'configured': True,
        'state': st,
        'entity_id': entity_id,
        'friendly_name': friendly,
        'error': '',
    }


def set_speaker_state(
    cfg: dict[str, Any], action: str = 'toggle'
) -> dict[str, Any]:
    """Send ``on``, ``off``, or ``toggle`` to the configured HA entity."""

    clean_action = str(action or 'toggle').strip().lower()
    if clean_action not in VALID_SPEAKER_ACTIONS:
        raise ValueError('action must be on, off, or toggle')

    url = sanitize_ha_url(cfg.get('ha_url'))
    token = sanitize_ha_token(cfg.get('ha_token'))
    entity_id = sanitize_ha_entity_id(cfg.get('ha_entity_id'))
    if not (url and token and entity_id):
        raise ValueError(
            'Home Assistant speaker switch is not configured in Settings'
        )

    service = _ACTION_TO_SERVICE[clean_action]
    endpoint = f'{url}/api/services/homeassistant/{service}'
    try:
        resp = requests.post(
            endpoint,
            headers=_headers(token),
            json={'entity_id': entity_id},
            timeout=HA_TIMEOUT_SECONDS,
        )
    except requests.RequestException as exc:
        logger.warning('Home Assistant speaker {} failed: {}', service, exc)
        return {
            'configured': True,
            'state': 'unknown',
            'entity_id': entity_id,
            'friendly_name': entity_id,
            'error': f'Could not reach Home Assistant ({type(exc).__name__})',
        }
    if resp.status_code == 401:
        return {
            'configured': True,
            'state': 'unknown',
            'entity_id': entity_id,
            'friendly_name': entity_id,
            'error': 'Home Assistant rejected the access token (401)',
        }
    if not resp.ok:
        return {
            'configured': True,
            'state': 'unknown',
            'entity_id': entity_id,
            'friendly_name': entity_id,
            'error': f'Home Assistant returned HTTP {resp.status_code}',
        }

    # HA returns a list of changed state objects (may be empty if already in
    # the requested state). Parse it first, else confirm via GET /api/states.
    try:
        changed = resp.json()
    except ValueError:
        changed = []
    if isinstance(changed, list):
        for entry in changed:
            if (
                isinstance(entry, dict)
                and str(entry.get('entity_id') or '').lower() == entity_id
            ):
                st, friendly = _extract_state_fields(entry, entity_id)
                logger.info('Home Assistant speaker {} -> {}', entity_id, st)
                return {
                    'configured': True,
                    'state': st,
                    'entity_id': entity_id,
                    'friendly_name': friendly,
                    'error': '',
                }
    return get_speaker_state(cfg)


def test_ha_connection(cfg: dict[str, Any]) -> dict[str, Any]:
    """Test Home Assistant speaker connectivity and entity existence."""

    if not sanitize_ha_url(cfg.get('ha_url')):
        return {
            'ok': False,
            'state': 'unknown',
            'friendly_name': '',
            'error': 'Enter a valid http:// or https:// Home Assistant URL',
        }
    if not sanitize_ha_token(cfg.get('ha_token')):
        return {
            'ok': False,
            'state': 'unknown',
            'friendly_name': '',
            'error': 'Enter a Home Assistant Long-Lived Access Token',
        }
    if not sanitize_ha_entity_id(cfg.get('ha_entity_id')):
        return {
            'ok': False,
            'state': 'unknown',
            'friendly_name': '',
            'error': 'Enter a valid Entity ID (for example switch.glosniki)',
        }
    res = get_speaker_state(cfg)
    return {
        'ok': not bool(res.get('error')),
        'state': res.get('state', 'unknown'),
        'friendly_name': res.get('friendly_name', ''),
        'error': res.get('error', ''),
    }
