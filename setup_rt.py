import argparse
import getpass
import json
import os
import uuid
from pathlib import Path

from index import RT_BASE_URL, RT_CAMERAS_URL, fetch_json

RT_IDENTITY_URL = 'https://keyapis.key.rt.ru/identity/api/v1/authorization/'


def rt_get(path, token):
    return fetch_json(RT_BASE_URL + path, headers={'Authorization': 'Bearer ' + token}, timeout=15)


def sms_login():
    headers = {'X-Device-Id': str(uuid.uuid4()),
               'Content-Type': 'text/plain;charset=UTF-8'}

    def identity_request(path, payload):
        return fetch_json(RT_IDENTITY_URL + path, 'POST', headers,
                          json.dumps(payload).encode(), 15)['data']

    code_dispatch = identity_request('send_code', {'phoneNumber': input('Телефон без +: ').strip()})
    return identity_request('login', {'code': getpass.getpass('SMS: '),
                                      'codeId': code_dispatch['codeId']})['accessToken']


def select_items(items, label, default):
    print(f'\n{label}:')
    for number, item in enumerate(items, 1):
        print(f"{number}. {item['name']}")
    while True:
        answer = input(f'Номера через запятую (Enter = {default}, 0 = ни одного): ').strip()
        if not answer:
            answer = default
        if answer == 'все':
            return items
        if answer == '0':
            return []
        try:
            chosen = {int(x.strip()) for x in answer.split(',')}
            if chosen and all(1 <= n <= len(items) for n in chosen):
                return [item for n, item in enumerate(items, 1) if n in chosen]
        except ValueError:
            pass
        print('Некорректный выбор')


def build_config(token):
    current_user = rt_get('/api/v3/app/users/current', token=token)['data']
    flats = {int(f['id']): f.get('name', '')
             for b in current_user['buildings'] for e in b['entrances']
             for floor in e['floors'] for f in floor['flats']}
    if not flats:
        raise ValueError('Квартиры не найдены')
    if len(flats) > 1:
        print('Внимание: проверьте принадлежность замков выбранной квартире.')
    if len(flats) == 1:
        flat_id = next(iter(flats))
    else:
        for candidate_id, name in flats.items():
            print(candidate_id, name)
        flat_id = int(input('ID нужной квартиры: '))
        if flat_id not in flats:
            raise ValueError('Неизвестная квартира')

    intercoms = rt_get('/api/v2/app/devices/intercom', token=token)['data']['devices']
    devices = []
    for intercom in intercoms:
        if intercom.get('is_active') is False:
            continue
        device_id = int(intercom['id'])
        name = (intercom.get('name_by_user')
                or intercom.get('name_by_company')
                or intercom.get('description')
                or f'Домофон {device_id}')
        devices.append({'id': device_id, 'name': name, 'code': True, 'smart_home': True})
    if not devices:
        raise ValueError('Домофоны не найдены')
    for device in devices:
        if sum(other['name'] == device['name'] for other in devices) > 1:
            device['name'] += f" {device['id']}"

    raw_cameras = fetch_json(RT_CAMERAS_URL, headers={'Authorization': 'Bearer ' + token}, timeout=15)['data']
    available_cameras = [{'uid': c['uid'], 'name': c.get('title') or c['uid']} for c in raw_cameras]

    smart_home_devices = select_items(devices, 'Замки для Умного дома', 'все')
    smart_home_ids = {d['id'] for d in smart_home_devices}
    for device in devices:
        device['smart_home'] = device['id'] in smart_home_ids

    for device in smart_home_devices:
        if not available_cameras:
            break
        print(f"\nКамера для замка «{device['name']}»:")
        for number, camera in enumerate(available_cameras, 1):
            print(f"{number}. {camera['name']}")
        while True:
            answer = input('Номер камеры (Enter = без камеры): ').strip()
            if not answer or answer == '0':
                break
            if answer.isdigit() and 1 <= int(answer) <= len(available_cameras):
                device['camera_uid'] = available_cameras.pop(int(answer) - 1)['uid']
                break
            print('Некорректный выбор')

    return {'flat_id': flat_id, 'devices': devices}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--sms', action='store_true')
    parser.add_argument('--output', default='rt_config.json')
    args = parser.parse_args()

    if args.sms:
        token = sms_login()
    else:
        token = os.getenv('RT_ACCESS_TOKEN') or getpass.getpass('Токен Ростелекома: ')
    token = token.strip().removeprefix('Bearer ').strip()
    if not token:
        raise ValueError('Пустой токен')

    config = build_config(token)
    Path(args.output).write_text(json.dumps(config, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print('RT_CONFIG =', json.dumps(config, ensure_ascii=False))
    print('Конфигурация сохранена:', args.output)
    if args.sms:
        if input('Показать токен для настройки облачной функции? [y/N]: ').lower() == 'y':
            print('RT_ACCESS_TOKEN =', token)


if __name__ == '__main__':
    main()