import json
import os
import re
from datetime import datetime
from functools import lru_cache
from time import monotonic, sleep
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zoneinfo import ZoneInfo

BASE = "https://household.key.rt.ru"
LOCK_CAP = "devices.capabilities.on_off"
CAMERAS_API = "https://keyapis.key.rt.ru/vc/api/v1/camera_video_data/list"
VIDEO_CAP = "devices.capabilities.video_stream"
CODE_COMMANDS = {
    "создай код",
    "создать код",
    "новый код",
    "выпусти код",
    "сгенерируй код",
    "новый код открытия двери",
}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


http = build_opener(NoRedirect())


# Утилиты


def log_error(prefix, exc):
    code = getattr(exc, "code", None)
    note = " (проверьте токен)" if code == 401 else ""
    print(f"{prefix}: {type(exc).__name__} {code or ''}{note}".strip())


def call(url, method="GET", headers=None, data=None, timeout=1.2):
    req = Request(url, data=data, headers=headers or {}, method=method)

    with http.open(req, timeout=timeout) as r:
        raw = r.read(2_000_000)

    return json.loads(raw) if raw.strip() else None


def dry_run():
    return os.getenv("DRY_RUN", "1") != "0"


def normalize(text):
    return " ".join(re.findall(r"[а-яa-z0-9]+", text.lower().replace("ё", "е")))


@lru_cache(maxsize=1)
def config():
    cfg = json.loads(os.environ["RT_CONFIG"])
    ids = [int(d["id"]) for d in cfg["devices"]]
    if int(cfg["flat_id"]) <= 0 or not ids:
        raise ValueError("Invalid configuration")
    if cfg.get("cameras"):
        raise ValueError("Move cameras to devices[].camera_uid")
    if min(ids) <= 0 or len(set(ids)) != len(ids):
        raise ValueError("Invalid device IDs")
    for device in cfg["devices"]:
        for flag in ("code", "smart_home"):
            if flag in device and type(device[flag]) is not bool:
                raise ValueError(f"Invalid {flag}")
    return cfg


# Авторизация


def authorized(token):
    if not isinstance(token, str) or not token or len(token) > 2048:
        print("AUTH: missing or invalid token")
        return False
    try:
        info = call(
            "https://login.yandex.ru/info?format=json",
            headers={"Authorization": "OAuth " + token},
            timeout=1.0,
        )
        user_ok = str(info.get("id")) == os.environ["YANDEX_USER_ID"]
        client_ok = info.get("client_id") == os.environ["YANDEX_CLIENT_ID"]
        print(f"AUTH: user_ok={user_ok} client_ok={client_ok}")
        return user_ok and client_ok
    except Exception as exc:
        log_error("AUTH ERROR", exc)
        return False


# Ростелеком Ключ


def rt_headers():
    token = os.environ["RT_ACCESS_TOKEN"].strip().removeprefix("Bearer ")
    return {"Authorization": f"Bearer {token}", "Accept": "application/json"}


def rt(path, method="GET", payload=None):
    headers = rt_headers()
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode()
    response = call(BASE + path, method, headers, data, timeout=1.3)
    if isinstance(response, dict) and response.get("error"):
        raise ValueError(f"RT API rejected {method}")
    return response


def open_door(device_id):
    if int(device_id) not in {int(d["id"]) for d in config()["devices"]}:
        raise ValueError("Unknown lock")
    if dry_run():
        print(f"DRY RUN: open {int(device_id)}")
    else:
        rt(f"/api/v2/app/devices/{int(device_id)}/open", "POST")


def generate_code():
    cfg = config()
    flat_id = int(cfg["flat_id"])
    ids = [int(d["id"]) for d in cfg["devices"] if d.get("code", True)]

    if not ids:
        raise ValueError("No code devices")
    if dry_run():
        return {"code": "00000"}

    started = monotonic()
    rt(f"/api/v2/app/flats/{flat_id}/intercode", "DELETE")
    print(f"RT DELETE OK: {monotonic() - started:.2f}s")

    # Удаление на стороне РТ может завершаться не сразу.
    sleep(0.5)

    started = monotonic()
    response = rt(
        "/api/v3/app/devices/codes/generate",
        "POST",
        {"flat_id": flat_id, "devices_ids": ids},
    )
    result = response["data"]
    code = str(result.get("code", ""))

    if not re.fullmatch(r"[0-9]{1,32}", code):
        raise ValueError("Unexpected code")

    result["code"] = code
    print(f"RT GENERATE OK: {monotonic() - started:.2f}s")
    return result


def camera_stream(uid):
    cameras = call(
        CAMERAS_API,
        headers=rt_headers(),
        timeout=1.5,
    )["data"]

    camera = next(c for c in cameras if c["uid"] == uid)

    server = urlsplit(camera["streamerUrl"])
    if (
        server.scheme != "https"
        or not server.hostname
        or not server.hostname.endswith(".camera.rt.ru")
        or server.username
        or server.password
    ):
        raise ValueError("Unexpected camera server")
    base = f"{server.scheme}://{server.netloc}"

    query = urlencode({
        "mp4-fragment-length": "0.5",
        "mp4-use-speed": "0",
        "mp4-afiller": "1",
        "token": camera["streamerToken"],
    })

    return f"{base}/stream/{uid}/live.mp4?{query}"


# Диалог Алисы


def reply(text, end=False, tts=None):
    response = {"text": text, "end_session": end}
    if tts:
        response["tts"] = tts
    return {"version": "1.0", "response": response}


def code_reply():
    result = generate_code()
    if dry_run():
        return reply("Тестовый код: 00000.", True)

    code = result["code"]
    text = f"Новый временный код: {code}."
    if result.get("expires_at"):
        try:
            tz = ZoneInfo(os.getenv("RT_TIMEZONE", "Europe/Moscow"))
            dt = datetime.fromisoformat(result["expires_at"].replace("Z", "+00:00"))
            text += f" Действует до {dt.astimezone(tz):%d.%m.%Y %H:%M}."
        except (ValueError, TypeError, AttributeError, KeyError) as exc:
            log_error("RT expiry", exc)

    return reply(text, True, tts="Новый временный код: " + " ".join(code) + ".")


def door_reply(target):
    devices = config()["devices"]
    matches = [d for d in devices if normalize(d["name"]) == target]
    if len(matches) != 1:
        return reply("Доступные замки: " + ", ".join(d["name"] for d in devices))

    device = matches[0]
    open_door(device["id"])
    if dry_run():
        return reply("Тест: дверь не открывалась.", True)
    return reply(f"Команда открытия отправлена: {device['name']}.", True)


def dialog(event):
    token = event.get("session", {}).get("user", {}).get("access_token")
    if not token:
        if "account_linking" in event.get("meta", {}).get("interfaces", {}):
            return {"version": "1.0", "start_account_linking": {}}
        return reply("Сначала привяжите аккаунт.", True)

    if not authorized(token):
        return reply("Нет доступа.", True)

    cmd = normalize(event.get("request", {}).get("command", ""))
    try:
        if cmd in CODE_COMMANDS:
            return code_reply()
        if cmd.startswith(("открой ", "открыть ")):
            return door_reply(cmd.split(" ", 1)[1])
        return reply("Скажите: открой и название замка, или создай код.")
    except Exception as exc:
        log_error("RT error", exc)
        return reply(
            "Не удалось подтвердить выполнение. Проверьте приложение Ключ перед повтором.",
            True,
        )


# Умный дом


def discovery_payload(allowed):
    devices = []
    for device_id, device in allowed.items():
        has_camera = bool(device.get("camera_uid"))
        capabilities = [{
            "type": LOCK_CAP,
            "retrievable": False,
            "reportable": False,
            "parameters": {"split": True},
        }]
        if has_camera:
            capabilities.append({
                "type": VIDEO_CAP,
                "retrievable": False,
                "reportable": False,
                "parameters": {"protocols": ["hls"]},
            })

        devices.append({
            "id": device_id,
            "name": device["name"],
            "type": "devices.types.camera" if has_camera else "devices.types.openable",
            "capabilities": capabilities,
            "properties": [],
        })
    return {"user_id": os.environ["YANDEX_USER_ID"], "devices": devices}


def action_error(device_id, code):
    return {"id": device_id, "action_result": {"status": "ERROR", "error_code": code}}


def run_actions(devices, allowed):
    # Не открываем несколько дверей одной групповой командой.
    if len(devices) != 1:
        return [action_error(d.get("id", ""), "INVALID_ACTION") for d in devices]

    item = devices[0]
    device_id = item.get("id", "")
    device = allowed.get(device_id)
    if device is None:
        return [action_error(device_id, "DEVICE_NOT_FOUND")]

    caps = item.get("capabilities", [])
    if len(caps) != 1:
        return [action_error(device_id, "INVALID_ACTION")]

    cap = caps[0]
    kind = cap.get("type")
    state = cap.get("state", {})
    instance = state.get("instance")
    value = state.get("value")
    camera_uid = device.get("camera_uid")
    result = {"instance": instance, "action_result": {"status": "DONE"}}

    try:
        if kind == VIDEO_CAP and camera_uid and instance == "get_stream":
            if not isinstance(value, dict) or "hls" not in value.get("protocols", []):
                return [action_error(device_id, "INVALID_ACTION")]
            # Прямой fMP4 уже проверен пользователем в приложении Яндекса.
            result["value"] = {"stream_url": camera_stream(camera_uid), "protocol": "hls"}
        elif kind == LOCK_CAP and instance == "on" and value is True:
            print(f"SMART HOME: open request {device_id}")
            open_door(device["id"])
        else:
            return [action_error(device_id, "INVALID_ACTION")]
    except Exception as exc:
        log_error("Smart home action", exc)
        return [action_error(device_id, "DEVICE_UNREACHABLE")]

    return [{"id": device_id, "capabilities": [{"type": kind, "state": result}]}]


def smart(event):
    headers = event.get("headers", {})
    rid = headers.get("request_id", "")
    kind = event.get("request_type")

    print("Smart home:", kind, rid)

    result = {"request_id": rid}

    if kind == "unlink":
        return result

    auth = headers.get("authorization", "")
    token = ""
    if isinstance(auth, str) and auth.lower().startswith("bearer "):
        token = auth[7:].strip()

    if not authorized(token):
        return {**result, "payload": {"error_code": "ACCOUNT_LINKING_ERROR"}}

    allowed = {
        f"rt-intercom-{d['id']}": d
        for d in config()["devices"]
        if d.get("smart_home", True)
    }

    devices = event.get("payload", {}).get("devices", [])

    if kind == "discovery":
        payload = discovery_payload(allowed)

    elif kind == "query":
        payload = {
            "devices": [
                {"id": i.get("id", ""), "capabilities": []}
                if i.get("id") in allowed
                else {"id": i.get("id", ""), "error_code": "DEVICE_NOT_FOUND"}
                for i in devices
            ]
        }

    elif kind == "action":
        payload = {"devices": run_actions(devices, allowed)}

    else:
        payload = {"error_code": "INVALID_ACTION"}

    return {**result, "payload": payload}


# Точка входа


def handler(event, context):
    if not isinstance(event, dict):
        return {"error": "Invalid request"}
    try:
        if "request_type" in event:
            return smart(event)
        if "session" in event:
            return dialog(event)
        return {"error": "Unsupported request"}
    except Exception as exc:
        log_error("UNHANDLED", exc)
        return {"error": "Internal error"}
