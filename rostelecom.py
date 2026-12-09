"""Запросы к API Ростелеком Ключ."""
import json
import os
import re
from datetime import datetime, timezone
from threading import Lock
from time import monotonic
from urllib.parse import urlencode, urlsplit
from uuid import UUID

from common import fetch_json, is_dry_run, mark_door_open

RT_BASE_URL = "https://household.key.rt.ru"
RT_CAMERAS_URL = "https://keyapis.key.rt.ru/vc/api/v1/camera_video_data/list"
code_lock = Lock()

# Ростелеком Ключ


def rt_headers():
    token = os.environ["RT_ACCESS_TOKEN"].strip().removeprefix("Bearer ")
    return {"Authorization": f"Bearer {token}", "Accept": "application/json"}


def rt_request(path, method="GET", payload=None):
    headers = rt_headers()
    body = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(payload).encode()
    response = fetch_json(RT_BASE_URL + path, method, headers, body, timeout=1.3)
    if isinstance(response, dict) and response.get("error"):
        raise ValueError(f"RT API rejected {method}")
    return response


# Кеш списка устройств действует только внутри экземпляра функции.
INTERCOM_CACHE_SECONDS = 60
intercom_lock = Lock()
intercom_cache = None
intercom_cache_time = 0


def get_intercoms(force_refresh=False):
    """Получить активные домофоны авторизованного аккаунта."""
    global intercom_cache, intercom_cache_time
    with intercom_lock:
        if (not force_refresh and intercom_cache is not None
                and monotonic() - intercom_cache_time < INTERCOM_CACHE_SECONDS):
            return intercom_cache

        response = rt_request("/api/v2/app/devices/intercom")
        devices = response["data"]["devices"]
        if not isinstance(devices, list):
            raise ValueError("Unexpected intercom list")

        intercoms = []
        seen_ids = set()
        for device in devices:
            if device.get("device_type") != "intercom" or device.get("is_active") is not True:
                continue
            device_id = int(device["id"])
            if device_id <= 0 or device_id in seen_ids:
                raise ValueError("Invalid intercom ID")
            seen_ids.add(device_id)
            supported = {cap["name"] for cap in device["capabilities"]
                         if cap.get("setup") is True}
            if "open_door" not in supported:
                continue
            camera_id = device.get("camera_id")
            intercoms.append({
                "id": device_id,
                "name": device.get("name_by_user") or device.get("name_by_company")
                        or device.get("description") or f"Домофон {device_id}",
                "camera_uid": str(UUID(camera_id)) if camera_id else None,
                "code": "temporary_key" in supported,
            })

        intercom_cache = intercoms
        intercom_cache_time = monotonic()
        return intercoms


# Кешируем только ID квартиры, а не персональные данные профиля.
FLAT_CACHE_SECONDS = 3600
flat_lock = Lock()
flat_cache = None
flat_cache_time = 0


def get_flat_id():
    """Получить единственную квартиру авторизованного аккаунта."""
    global flat_cache, flat_cache_time
    with flat_lock:
        if flat_cache is not None and monotonic() - flat_cache_time < FLAT_CACHE_SECONDS:
            return flat_cache

        response = rt_request("/api/v3/app/users/current")
        flat_ids = set()
        for building in response["data"]["buildings"]:
            for entrance in building["entrances"]:
                for floor in entrance["floors"]:
                    for flat in floor["flats"]:
                        flat_id = int(flat["id"])
                        if flat_id <= 0:
                            raise ValueError("Invalid flat ID")
                        flat_ids.add(flat_id)

        if len(flat_ids) != 1:
            raise ValueError("Expected exactly one flat")

        flat_cache = flat_ids.pop()
        flat_cache_time = monotonic()
        return flat_cache


def open_door(device_id):
    if int(device_id) not in {int(d["id"]) for d in get_intercoms()}:
        raise ValueError("Unknown lock")
    if is_dry_run():
        print(f"DRY RUN: open {int(device_id)}")
    else:
        rt_request(f"/api/v2/app/devices/{int(device_id)}/open", "POST")
    mark_door_open(device_id)


def generate_code():
    flat_id = get_flat_id()
    code_device_ids = [int(d["id"]) for d in get_intercoms() if d.get("code", True)]

    if not code_device_ids:
        raise ValueError("No code devices")
    if is_dry_run():
        return {"code": "00000"}

    response = rt_request(
        "/api/v3/app/devices/codes/generate",
        "POST",
        {"flat_id": flat_id, "devices_ids": code_device_ids},
    )
    code_data = response["data"]
    code = str(code_data.get("code", ""))

    if not re.fullmatch(r"[0-9]{1,9}", code):
        raise ValueError("Unexpected code")

    code_data["code"] = code
    print("RT GENERATE OK")
    return code_data


def read_temporary_code():
    """Вернуть последний действующий временный код настроенной квартиры."""
    if is_dry_run():
        return ""

    flat_id = get_flat_id()
    response = rt_request("/api/v3/app/devices/codes?types=temporary")
    items = response["data"]["items"]
    if not isinstance(items, list):
        raise ValueError("Unexpected code list")

    now = datetime.now(timezone.utc)
    active_codes = []
    for item in items:
        if item["type"] != "temporary" or int(item["flat"]["id"]) != flat_id:
            continue
        begin_at = datetime.fromisoformat(item["begin_at"].replace("Z", "+00:00"))
        expires_at = datetime.fromisoformat(item["expires_at"].replace("Z", "+00:00"))
        if begin_at <= now < expires_at:
            code = item["code"]
            if not isinstance(code, str) or not re.fullmatch(r"[0-9]{1,9}", code):
                raise ValueError("Code cannot be displayed as meter reading")
            active_codes.append((begin_at, code))

    if not active_codes:
        return ""
    return max(active_codes, key=lambda item: item[0])[1]


def get_or_create_temporary_code():
    """Получить действующий код или выпустить новый, если его нет."""
    if is_dry_run():
        return ""

    # Защита от одновременного выпуска в одном экземпляре функции.
    with code_lock:
        code = read_temporary_code()
        if code:
            return code
        return generate_code()["code"]


def camera_stream_url(camera_uid):
    """Получить свежую ссылку на поток настроенной камеры."""
    camera_uid = str(UUID(camera_uid))
    cameras = fetch_json(
        RT_CAMERAS_URL,
        headers=rt_headers(),
        timeout=1.5,
    )["data"]

    camera = next(c for c in cameras if c["uid"] == camera_uid)

    server = urlsplit(camera["streamerUrl"])
    if (
        server.scheme != "https"
        or not server.hostname
        or not server.hostname.endswith(".camera.rt.ru")
        or server.username
        or server.password
    ):
        raise ValueError("Unexpected camera server")
    server_url = f"{server.scheme}://{server.netloc}"

    query = urlencode({
        "mp4-fragment-length": "0.5",
        "mp4-use-speed": "0",
        "mp4-afiller": "1",
        "token": camera["streamerToken"],
    })

    return f"{server_url}/stream/{camera_uid}/live.mp4?{query}"
