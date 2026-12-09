"""Настройки PUSH. Переменные окружения имеют приоритет."""
import json
import os
from urllib.parse import parse_qs, urlsplit


def load_credentials():
    raw = os.environ['RT_PUSH_CREDENTIALS'].strip()
    credentials = json.loads(raw)
    if not isinstance(credentials, dict):
        raise ValueError('Expected PUSH credentials object')
    return credentials


def push_secret():
    if 'RT_PUSH_SECRET' in os.environ:
        return os.environ['RT_PUSH_SECRET']
    # Без настроенной подписки запрос по-прежнему отклоняется.
    try:
        endpoint = load_credentials()['endpoint']
        values = parse_qs(urlsplit(endpoint).query).get('push_secret', [])
        return values[0] if len(values) == 1 else ''
    except (KeyError, ValueError, TypeError, AttributeError):
        return ''

