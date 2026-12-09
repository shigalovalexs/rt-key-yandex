import base64
import hmac
import json
import os
import uuid
from time import time

from common import fetch_json, log_error, intercom_id, is_door_open
from rostelecom import get_intercoms, open_door, get_or_create_temporary_code, camera_stream_url
from decrypt_push import decrypt_push
from push_config import push_secret

ON_OFF_CAPABILITY = "devices.capabilities.on_off"
VIDEO_STREAM_CAPABILITY = "devices.capabilities.video_stream"
PUSH_MAX_AGE_SECONDS = 60
PUSH_CLOCK_SKEW_SECONDS = 10
PUSH_DEDUP_SECONDS = 300
PUSH_MAX_BODY_LENGTH = 100000
EVENT_PROPERTY = "devices.properties.event"
METER_PROPERTY = "devices.properties.float"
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


# Умный дом


def discovery_payload(allowed_devices):
    devices = []
    for yandex_id, device in allowed_devices.items():
        capabilities = [{
            "type": ON_OFF_CAPABILITY,
            "retrievable": True,
            "reportable": False,
            "parameters": {"split": False},
        }]

        if device.get("camera_uid"):
            capabilities.append({
                "type": VIDEO_STREAM_CAPABILITY,
                "retrievable": False,
                "reportable": False,
                "parameters": {"protocols": ["hls"]},
            })

        devices.append({
            "id": yandex_id,
            "name": device["name"],
            "type": "devices.types.openable.intercom",
            "capabilities": capabilities,
            # Событие звонка поступает через PUSH.
            "properties": [{
                "type": EVENT_PROPERTY,
                "retrievable": False,
                "reportable": True,
                "parameters": {"instance": "button", "events": [{"value": "click"}]},
            }, {
                "type": METER_PROPERTY,
                "retrievable": True,
                "reportable": False,
                "parameters": {"instance": "meter"},
            }],
        })
    return {"user_id": os.environ["YANDEX_USER_ID"], "devices": devices}


def device_state(yandex_id, device, meter_value):
    result = {
        "id": yandex_id,
        "capabilities": [
            {
                "type": ON_OFF_CAPABILITY,
                "state": {"instance": "on", "value": is_door_open(device["id"])},
            },
        ],
    }

    if meter_value is not None:
        result["properties"] = [{
            "type": METER_PROPERTY,
            "state": {"instance": "meter", "value": meter_value},
        }]
    return result


def read_meter_value():
    """Получить общий код для всех домофонов; None означает ошибку."""
    if os.getenv("METER_TEST_MODE", "0") == "1":
        return 12345
    try:
        code = get_or_create_temporary_code()
        return int(code) if code else 0
    except Exception as error:
        log_error("Meter query", error)
        return None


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
    cap_state = {"instance": instance, "action_result": {"status": "DONE"}}

    try:
        if cap_type == VIDEO_STREAM_CAPABILITY and instance == "get_stream" and device.get("camera_uid"):
            if not isinstance(value, dict) or "hls" not in value.get("protocols", []):
                return [action_error(yandex_id, "INVALID_ACTION")]
            cap_state["value"] = {
                "stream_url": camera_stream_url(device["camera_uid"]),
                "protocol": "hls",
            }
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

    try:
        allowed_devices = {
            intercom_id(device["id"]): device
            for device in get_intercoms(force_refresh=request_type == "discovery")
        }
    except Exception as exc:
        log_error("Intercom list", exc)
        return {**response, "payload": {"error_code": "INTERNAL_ERROR"}}

    requested_devices = event.get("payload", {}).get("devices", [])

    if request_type == "discovery":
        payload = discovery_payload(allowed_devices)

    elif request_type == "query":
        payload = {"devices": []}
        meter_value = None
        if any(device.get("id") in allowed_devices for device in requested_devices):
            meter_value = read_meter_value()
        for requested_device in requested_devices:
            device_id = requested_device.get("id", "")
            if device_id in allowed_devices:
                state = device_state(device_id, allowed_devices[device_id], meter_value)
            else:
                state = {"id": device_id, "error_code": "DEVICE_NOT_FOUND"}
            payload["devices"].append(state)

    elif request_type == "action":
        payload = {"devices": run_actions(requested_devices, allowed_devices)}

    else:
        payload = {"error_code": "INVALID_ACTION"}

    return {**response, "payload": payload}


# Входящие вызовы Ростелекома


def send_button_click(device_id):
    yandex_id = intercom_id(device_id)
    if os.getenv('PUSH_DRY_RUN', '1') != '0':
        print(f'PUSH DRY RUN: {yandex_id}')
        return
    url = ('https://dialogs.yandex.net/api/v1/skills/'
           + os.environ['YANDEX_SKILL_ID'] + '/callback/state')
    payload = {
        'ts': time(),
        'payload': {
            'user_id': os.environ['YANDEX_USER_ID'],
            'devices': [{
                'id': yandex_id,
                'properties': [{
                    'type': EVENT_PROPERTY,
                    'state': {'instance': 'button', 'value': 'click'},
                }],
            }],
        },
    }
    result = fetch_json(
        url, method='POST',
        headers={'Authorization': 'OAuth ' + os.environ['YANDEX_CALLBACK_TOKEN'],
                 'Content-Type': 'application/json'},
        body=json.dumps(payload).encode(), timeout=3.0)
    if not isinstance(result, dict) or result.get('status') != 'ok':
        raise RuntimeError('Callback rejected or unexpected response')
    print(f'BUTTON CLICK OK: {yandex_id}')


def reserve_push(device_id, request_id):
    # Локальная дедупликация: атомарное резервирование в одном экземпляре.
    directory = os.path.join('/tmp', 'rt-push-seen')
    os.makedirs(directory, mode=0o700, exist_ok=True)
    for entry in os.scandir(directory):
        try:
            if time() - entry.stat().st_mtime > PUSH_DEDUP_SECONDS:
                os.unlink(entry.path)
        except FileNotFoundError:
            pass
    path = os.path.join(directory, f'{device_id}-{request_id}')
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
    except FileExistsError:
        return None
    return path


def process_rt_push(payload):
    data = payload.get('data')
    if not isinstance(data, dict) or data.get('push_type') != 'wss':
        return 'ignored'
    device_id = int(data['device_id'])
    request_id = str(uuid.UUID(data['request_id']))
    age = time() - int(data['call_created_at']) / 1000
    if not -PUSH_CLOCK_SKEW_SECONDS <= age <= PUSH_MAX_AGE_SECONDS:
        return 'expired'
    allowed = {int(device['id']) for device in get_intercoms()}
    if device_id not in allowed:
        return 'unknown_device'
    path = reserve_push(device_id, request_id)
    if path is None:
        return 'duplicate'
    try:
        send_button_click(device_id)
    except Exception:
        # Разрешаем повтор доставки; таймаут callback может дать дубль.
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        raise
    return 'ok'


def push_response(status, result):
    return {'statusCode': status, 'headers': {'Content-Type': 'application/json'},
            'body': json.dumps({'status': result})}


def handle_rt_push(event, headers):
    secret = push_secret()
    params = event.get('queryStringParameters') or {}
    supplied = params.get('push_secret', '')
    if (len(secret) < 32 or not isinstance(supplied, str)
            or not hmac.compare_digest(secret.encode(), supplied.encode())):
        return push_response(403, 'forbidden')
    if event.get('httpMethod') != 'POST':
        return push_response(405, 'method_not_allowed')
    if headers.get('content-encoding', '').lower() != 'aesgcm':
        return push_response(415, 'unsupported_encoding')
    try:
        body = event['body']
        if not isinstance(body, str) or len(body) > PUSH_MAX_BODY_LENGTH:
            raise ValueError('Invalid body')
        if event.get('isBase64Encoded') is not True:
            raise ValueError('Expected binary body encoded as base64')
        ciphertext = base64.b64decode(body, validate=True)
        payload = decrypt_push(headers, ciphertext)
    except Exception as exc:
        log_error('PUSH DECRYPT', exc)
        return push_response(400, 'invalid_push')
    try:
        result = process_rt_push(payload)
    except (ValueError, KeyError, TypeError) as exc:
        log_error('PUSH DATA', exc)
        return push_response(400, 'invalid_data')
    except Exception as exc:
        log_error('PUSH CALLBACK', exc)
        return push_response(502, 'callback_failed')
    print('PUSH RESULT:', result)
    return push_response(200, result)


# Точка входа


def is_push_request(event, headers):
    return ('httpMethod' in event and
            (headers.get('content-encoding', '').lower() in ('aesgcm', 'aes128gcm')
             or 'push_secret' in (event.get('queryStringParameters') or {})))


def handler(event, context):
    if not isinstance(event, dict):
        return {"error": "Invalid request"}
    try:
        headers = {str(k).lower(): v for k, v in (event.get('headers') or {}).items()}
        if is_push_request(event, headers):
            return handle_rt_push(event, headers)
        if "request_type" in event:
            return handle_smart_home(event)
        return {"error": "Unsupported request"}
    except Exception as exc:
        log_error("UNHANDLED", exc)
        return {"error": "Internal error"}
