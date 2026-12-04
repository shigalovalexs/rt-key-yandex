import json
import os
import re
from datetime import datetime
from time import monotonic, sleep
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zoneinfo import ZoneInfo

RT_BASE_URL = "https://household.key.rt.ru"
RT_CAMERAS_URL = "https://keyapis.key.rt.ru/vc/api/v1/camera_video_data/list"
ON_OFF_CAPABILITY = "devices.capabilities.on_off"
VIDEO_STREAM_CAPABILITY = "devices.capabilities.video_stream"
CODE_COMMANDS = {
    "создай код",
    "создать код",
    "новый код",
    "выпусти код",
    "сгенерируй код",
    "новый код открытия двери",
}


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


def normalize_text(text):
    return " ".join(re.findall(r"[а-яa-z0-9]+", text.lower().replace("ё", "е")))


def load_config():
    cfg = json.loads(os.environ["RT_CONFIG"])
    device_ids = [int(d["id"]) for d in cfg["devices"]]
    if int(cfg["flat_id"]) <= 0 or not device_ids:
        raise ValueError("Invalid configuration")
    if cfg.get("cameras"):
        raise ValueError("Move cameras to devices[].camera_uid")
    if min(device_ids) <= 0 or len(set(device_ids)) != len(device_ids):
        raise ValueError("Invalid device IDs")
    for device in cfg["devices"]:
        for flag in ("code", "smart_home"):
            if flag in device and type(device[flag]) is not bool:
                raise ValueError(f"Invalid {flag}")
    return cfg


# Авторизация


def is_authorized(token):
    if not isinstance(token, str) or not token or len(token) > 2048:
        print("AUTH: missing or invalid token")
        return False
    try:
        profile = fetch_json(
            "https://login.yandex.ru/info?format=json",
            headers={"Authorization": "OAuth " + token},
            timeout=1.0,
        )
        user_ok = str(profile.get("id")) == os.environ["YANDEX_USER_ID"]
        client_ok = profile.get("client_id") == os.environ["YANDEX_CLIENT_ID"]
        print(f"AUTH: user_ok={user_ok} client_ok={client_ok}")
        return user_ok and client_ok
    except Exception as exc:
        log_error("AUTH ERROR", exc)
        return False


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


def open_door(device_id):
    if int(device_id) not in {int(d["id"]) for d in load_config()["devices"]}:
        raise ValueError("Unknown lock")
    if is_dry_run():
        print(f"DRY RUN: open {int(device_id)}")
    else:
        rt_request(f"/api/v2/app/devices/{int(device_id)}/open", "POST")


def generate_code():
    cfg = load_config()
    flat_id = int(cfg["flat_id"])
    code_device_ids = [int(d["id"]) for d in cfg["devices"] if d.get("code", True)]

    if not code_device_ids:
        raise ValueError("No code devices")
    if is_dry_run():
        return {"code": "00000"}

    started = monotonic()
    rt_request(f"/api/v2/app/flats/{flat_id}/intercode", "DELETE")
    print(f"RT DELETE OK: {monotonic() - started:.2f}s")

    # Удаление на стороне РТ может завершаться не сразу.
    sleep(0.5)

    started = monotonic()
    response = rt_request(
        "/api/v3/app/devices/codes/generate",
        "POST",
        {"flat_id": flat_id, "devices_ids": code_device_ids},
    )
    code_data = response["data"]
    code = str(code_data.get("code", ""))

    if not re.fullmatch(r"[0-9]{1,32}", code):
        raise ValueError("Unexpected code")

    code_data["code"] = code
    print(f"RT GENERATE OK: {monotonic() - started:.2f}s")
    return code_data


def camera_stream_url(camera_uid):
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


# Диалог Алисы


def alice_reply(text, end_session=False, tts=None):
    response = {"text": text, "end_session": end_session}
    if tts:
        response["tts"] = tts
    return {"version": "1.0", "response": response}


def new_code_reply():
    code_data = generate_code()
    if is_dry_run():
        return alice_reply("Тестовый код: 00000.", True)

    code = code_data["code"]
    text = f"Новый временный код: {code}."
    if code_data.get("expires_at"):
        try:
            local_tz = ZoneInfo(os.getenv("RT_TIMEZONE", "Europe/Moscow"))
            expires_at = datetime.fromisoformat(code_data["expires_at"].replace("Z", "+00:00"))
            text += f" Действует до {expires_at.astimezone(local_tz):%d.%m.%Y %H:%M}."
        except (ValueError, TypeError, AttributeError, KeyError) as exc:
            log_error("RT expiry", exc)

    return alice_reply(text, True, tts="Новый временный код: " + " ".join(code) + ".")


def open_door_reply(lock_name):
    devices = load_config()["devices"]
    matches = [d for d in devices if normalize_text(d["name"]) == lock_name]
    if len(matches) != 1:
        return alice_reply("Доступные замки: " + ", ".join(d["name"] for d in devices))

    device = matches[0]
    open_door(device["id"])
    if is_dry_run():
        return alice_reply("Тест: дверь не открывалась.", True)
    return alice_reply(f"Команда открытия отправлена: {device['name']}.", True)


def handle_dialog(event):
    token = event.get("session", {}).get("user", {}).get("access_token")
    if not token:
        if "account_linking" in event.get("meta", {}).get("interfaces", {}):
            return {"version": "1.0", "start_account_linking": {}}
        return alice_reply("Сначала привяжите аккаунт.", True)

    if not is_authorized(token):
        return alice_reply("Нет доступа.", True)

    command = normalize_text(event.get("request", {}).get("command", ""))
    try:
        if command in CODE_COMMANDS:
            return new_code_reply()
        if command.startswith(("открой ", "открыть ")):
            return open_door_reply(command.split(" ", 1)[1])
        return alice_reply("Скажите: открой и название замка, или создай код.")
    except Exception as exc:
        log_error("RT error", exc)
        return alice_reply(
            "Не удалось подтвердить выполнение. Проверьте приложение Ключ перед повтором.",
            True,
        )


# Умный дом


def discovery_payload(allowed_devices):
    devices = []
    for yandex_id, device in allowed_devices.items():
        has_camera = bool(device.get("camera_uid"))
        capabilities = [{
            "type": ON_OFF_CAPABILITY,
            "retrievable": False,
            "reportable": False,
            "parameters": {"split": True},
        }]
        if has_camera:
            capabilities.append({
                "type": VIDEO_STREAM_CAPABILITY,
                "retrievable": False,
                "reportable": False,
                "parameters": {"protocols": ["hls"]},
            })

        devices.append({
            "id": yandex_id,
            "name": device["name"],
            "type": "devices.types.camera" if has_camera else "devices.types.openable",
            "capabilities": capabilities,
            "properties": [],
        })
    return {"user_id": os.environ["YANDEX_USER_ID"], "devices": devices}


def action_error(yandex_id, error_code):
    return {"id": yandex_id, "action_result": {"status": "ERROR", "error_code": error_code}}


def run_actions(requested_devices, allowed_devices):
    # Не открываем несколько дверей одной групповой командой.
    if len(requested_devices) != 1:
        return [action_error(d.get("id", ""), "INVALID_ACTION") for d in requested_devices]

    requested = requested_devices[0]
    yandex_id = requested.get("id", "")
    device = allowed_devices.get(yandex_id)
    if device is None:
        return [action_error(yandex_id, "DEVICE_NOT_FOUND")]

    capabilities = requested.get("capabilities", [])
    if len(capabilities) != 1:
        return [action_error(yandex_id, "INVALID_ACTION")]

    capability = capabilities[0]
    cap_type = capability.get("type")
    state = capability.get("state", {})
    instance = state.get("instance")
    value = state.get("value")
    camera_uid = device.get("camera_uid")
    cap_state = {"instance": instance, "action_result": {"status": "DONE"}}

    try:
        if cap_type == VIDEO_STREAM_CAPABILITY and camera_uid and instance == "get_stream":
            if not isinstance(value, dict) or "hls" not in value.get("protocols", []):
                return [action_error(yandex_id, "INVALID_ACTION")]
            # Прямой fMP4 уже проверен пользователем в приложении Яндекса.
            cap_state["value"] = {"stream_url": camera_stream_url(camera_uid), "protocol": "hls"}
        elif cap_type == ON_OFF_CAPABILITY and instance == "on" and value is True:
            print(f"SMART HOME: open request {yandex_id}")
            open_door(device["id"])
        else:
            return [action_error(yandex_id, "INVALID_ACTION")]
    except Exception as exc:
        log_error("Smart home action", exc)
        return [action_error(yandex_id, "DEVICE_UNREACHABLE")]

    return [{"id": yandex_id, "capabilities": [{"type": cap_type, "state": cap_state}]}]


def handle_smart_home(event):
    headers = event.get("headers", {})
    request_id = headers.get("request_id", "")
    request_type = event.get("request_type")

    print("Smart home:", request_type, request_id)

    response = {"request_id": request_id}

    if request_type == "unlink":
        return response

    auth_header = headers.get("authorization", "")
    token = ""
    if isinstance(auth_header, str) and auth_header.lower().startswith("bearer "):
        token = auth_header[7:].strip()

    if not is_authorized(token):
        return {**response, "payload": {"error_code": "ACCOUNT_LINKING_ERROR"}}

    allowed_devices = {
        f"rt-intercom-{d['id']}": d
        for d in load_config()["devices"]
        if d.get("smart_home", True)
    }

    requested_devices = event.get("payload", {}).get("devices", [])

    if request_type == "discovery":
        payload = discovery_payload(allowed_devices)

    elif request_type == "query":
        payload = {
            "devices": [
                {"id": d.get("id", ""), "capabilities": []}
                if d.get("id") in allowed_devices
                else {"id": d.get("id", ""), "error_code": "DEVICE_NOT_FOUND"}
                for d in requested_devices
            ]
        }

    elif request_type == "action":
        payload = {"devices": run_actions(requested_devices, allowed_devices)}

    else:
        payload = {"error_code": "INVALID_ACTION"}

    return {**response, "payload": payload}


# Точка входа


def handler(event, context):
    if not isinstance(event, dict):
        return {"error": "Invalid request"}
    try:
        if "request_type" in event:
            return handle_smart_home(event)
        if "session" in event:
            return handle_dialog(event)
        return {"error": "Unsupported request"}
    except Exception as exc:
        log_error("UNHANDLED", exc)
        return {"error": "Internal error"}