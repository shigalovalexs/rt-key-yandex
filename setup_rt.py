import argparse
import getpass
import json
import os
import uuid
from pathlib import Path
from index import call, BASE, CAMERAS_API

def rt(path, token):
    return call(BASE + path, headers={"Authorization": "Bearer " + token}, timeout=15)

IDENTITY = 'https://keyapis.key.rt.ru/identity/api/v1/authorization/'


def sms_login():
    headers = {'X-Device-Id': str(uuid.uuid4()),
               'Content-Type': 'text/plain;charset=UTF-8'}
    def request(path, payload):
        return call(IDENTITY + path, 'POST', headers,
                    json.dumps(payload).encode(), 15)['data']
    dispatch = request('send_code', {'phoneNumber': input('Телефон без +: ').strip()})
    return request('login', {'code': getpass.getpass('SMS: '),
                             'codeId': dispatch['codeId']})['accessToken']


def discover(token):
    user = rt('/api/v3/app/users/current', token=token)['data']
    flats = {int(f['id']): f.get('name', '')
             for b in user['buildings'] for e in b['entrances']
             for floor in e['floors'] for f in floor['flats']}
    if not flats:
        raise ValueError('Квартиры не найдены')
    if len(flats) > 1:
        print('Внимание: проверьте принадлежность замков выбранной квартире.')
    if len(flats) == 1:
        flat_id = next(iter(flats))
    else:
        for fid, name in flats.items():
            print(fid, name)
        flat_id = int(input('ID нужной квартиры: '))
        if flat_id not in flats:
            raise ValueError('Неизвестная квартира')
    items = rt('/api/v2/app/devices/intercom', token=token)['data']['devices']
    devices = []
    for d in items:
        if d.get('is_active') is False:
            continue
        did = int(d['id'])
        name = d.get('name_by_user') or d.get('name_by_company') or d.get('description') or f'Домофон {did}'
        devices.append({'id': did, 'name': name, 'code': True, 'smart_home': True})
    if not devices:
        raise ValueError('Домофоны не найдены')
    for d in devices:
        if sum(x['name'] == d['name'] for x in devices) > 1:
            d['name'] += f" {d['id']}"
    cameras = call(CAMERAS_API, headers={'Authorization': 'Bearer ' + token}, timeout=15)['data']
    cameras = [{'uid': c['uid'], 'name': c.get('title') or c['uid']} for c in cameras]

    def select(items, label, default):
        print(f'\n{label}:')
        for i, item in enumerate(items, 1):
            print(f"{i}. {item['name']}")
        while True:
            value = input(f'Номера через запятую (Enter = {default}, 0 = ни одного): ').strip()
            if not value:
                value = default
            if value == 'все':
                return items
            if value == '0':
                return []
            try:
                indices = {int(x.strip()) for x in value.split(',')}
                if indices and all(1 <= i <= len(items) for i in indices):
                    return [item for i, item in enumerate(items, 1) if i in indices]
            except ValueError:
                pass
            print('Некорректный выбор')

    visible = select(devices, 'Замки для Умного дома', 'все')
    visible_ids = {d['id'] for d in visible}
    for d in devices:
        d['smart_home'] = d['id'] in visible_ids
    for device in visible:
        if not cameras:
            break
        print(f"\nКамера для замка «{device['name']}»:")
        for i, camera in enumerate(cameras, 1):
            print(f"{i}. {camera['name']}")
        while True:
            value = input('Номер камеры (Enter = без камеры): ').strip()
            if not value or value == '0':
                break
            if value.isdigit() and 1 <= int(value) <= len(cameras):
                device['camera_uid'] = cameras.pop(int(value) - 1)['uid']
                break
            print('Некорректный выбор')
    return {'flat_id': flat_id, 'devices': devices}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--sms', action='store_true')
    parser.add_argument('--output', default='rt_config.json')
    args = parser.parse_args()
    token = sms_login() if args.sms else (os.getenv('RT_ACCESS_TOKEN') or getpass.getpass('Токен Ростелекома: '))
    token = token.strip().removeprefix('Bearer ').strip()
    if not token:
        raise ValueError('Пустой токен')
    cfg = discover(token)
    Path(args.output).write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print('RT_CONFIG =', json.dumps(cfg, ensure_ascii=False))
    print('Конфигурация сохранена:', args.output)
    if args.sms:
        if input('Показать токен для настройки облачной функции? [y/N]: ').lower() == 'y':
            print('RT_ACCESS_TOKEN =', token)


if __name__ == '__main__':
    main()
