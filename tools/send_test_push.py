"""Send a fresh synthetic encrypted intercom notification to your own function."""
import argparse
import base64
import getpass
import json
import os
import re
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit, parse_qs, urlencode, urlunsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler
from urllib.error import HTTPError, URLError
import http_ece
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives import serialization

def b64(b):
    return base64.urlsafe_b64encode(b).decode().rstrip('=')

def unb64(s):
    return base64.urlsafe_b64decode(s + '=' * (-len(s) % 4))

def make_push(c, device_id):
    w = c['webpush']
    sender = ec.generate_private_key(ec.SECP256R1())
    dh = sender.public_key().public_bytes(serialization.Encoding.X962,
                                          serialization.PublicFormat.UncompressedPoint)
    salt = os.urandom(16)
    payload = {'priority': 'normal', 'data': {
        'device_id': str(device_id), 'device_title': 'TEST',
        'Title': 'TEST: intercom', 'push_type': 'wss',
        'request_id': str(uuid.uuid4()),
        'call_created_at': str(int(time.time()*1000)),
        'Sound': '', 'Body': '', 'Badge': '0'},
        'fcmMessageId': str(uuid.uuid4())}
    body = http_ece.encrypt(json.dumps(payload).encode(), salt=salt,
                            private_key=sender, dh=unb64(w['publicKey']),
                            auth_secret=unb64(w['auth']), rs=4096, version='aesgcm')
    headers = {'Content-Encoding': 'aesgcm', 'Encryption': 'salt='+b64(salt)+';rs=4096',
               'Crypto-Key': 'dh='+b64(dh), 'Content-Type': 'application/octet-stream'}
    return body, headers, payload

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None

def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('credentials', type=Path)
    p.add_argument('--device-id', type=int, required=True)
    p.add_argument('--repeat', action='store_true', help='Repeat identical ciphertext once')
    args = p.parse_args()
    c = json.loads(args.credentials.read_text(encoding='utf-8-sig'))
    u = urlsplit(c['endpoint'])
    if u.scheme != 'https' or u.netloc != 'functions.yandexcloud.net' or not re.fullmatch(r'/[a-z0-9]{20}', u.path) or u.fragment:
        raise SystemExit('Invalid Cloud Function endpoint.')
    if args.device_id <= 0:
        raise SystemExit('Device ID must be positive.')
    secret = parse_qs(u.query).get('push_secret', [''])[0] or getpass.getpass('RT_PUSH_SECRET: ')
    if len(secret) < 32:
        raise SystemExit('Missing or too short secret')
    url = urlunsplit((u.scheme, u.netloc, u.path, urlencode({'push_secret': secret}), ''))
    body, headers, payload = make_push(c, args.device_id)
    print('TEST request_id:', payload['data']['request_id'])
    print('TEST device:', args.device_id)
    op = build_opener(NoRedirect())
    for _ in range(2 if args.repeat else 1):
        try:
            with op.open(Request(url, data=body, headers=headers, method='POST'), timeout=20) as r:
                print('HTTP', r.status, r.read(4096).decode(errors='replace'))
        except HTTPError as e:
            print('HTTP', e.code, e.read(4096).decode(errors='replace'))
            break
        except URLError as e:
            print('Network error:', type(e.reason).__name__)
            break

if __name__ == '__main__':
    main()
