"""Общие настройки, HTTP-запросы и локальное состояние двери."""
import json
import os
from time import time
from urllib.request import HTTPRedirectHandler, Request, build_opener

DOOR_OPEN_SECONDS = 5

class NoRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


opener = build_opener(NoRedirectHandler())


# Утилиты


def log_error(context, exc):
    status = getattr(exc, "code", None)
    note = " (проверьте токен)" if status == 401 else ""
    print(f"{context}: {type(exc).__name__} {status or ''}{note}".strip())


def fetch_json(url, method="GET", headers=None, body=None, timeout=1.2):
    request = Request(url, data=body, headers=headers or {}, method=method)

    with opener.open(request, timeout=timeout) as response:
        raw_body = response.read(2_000_000)

    return json.loads(raw_body) if raw_body.strip() else None


def is_dry_run():
    return os.getenv("DRY_RUN", "1") != "0"


def intercom_id(device_id):
    return f"rt-intercom-{device_id}"


# Состояния


def door_state_path(device_id):
    return os.path.join(os.getenv("STATE_DIR", "/tmp"), f"door-{int(device_id)}")


def mark_door_open(device_id):
    try:
        with open(door_state_path(device_id), "w") as file:
            file.write(str(time()))
    except OSError as exc:
        # Команда уже отправлена: ошибка записи не должна выглядеть как отказ.
        log_error("State write", exc)


def is_door_open(device_id):
    try:
        with open(door_state_path(device_id)) as file:
            opened_at = float(file.read())
    except (OSError, ValueError):
        return False
    return 0 <= time() - opened_at < DOOR_OPEN_SECONDS


