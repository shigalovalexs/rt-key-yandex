import base64
import json
import re

from push_config import load_credentials


def b64decode(value):
    value = value.strip()
    return base64.urlsafe_b64decode(value + '=' * (-len(value) % 4))


def parse_header(value):
    return dict(re.findall(r'([\w-]+)\s*=\s*"?([^;,"\s]+)', value))


def decrypt_push(headers, ciphertext):
    import http_ece
    from cryptography.hazmat.primitives import serialization

    if headers.get('content-encoding', '').lower() != 'aesgcm':
        raise ValueError('Unsupported encryption')
    webpush = load_credentials()['webpush']
    private_key = serialization.load_der_private_key(
        b64decode(webpush['privateKey']), password=None)
    encryption = parse_header(headers['encryption'])
    crypto_params = parse_header(headers['crypto-key'])
    plaintext = http_ece.decrypt(
        ciphertext, salt=b64decode(encryption['salt']),
        private_key=private_key, dh=b64decode(crypto_params['dh']),
        auth_secret=b64decode(webpush['auth']),
        rs=int(encryption.get('rs', 4096)), version='aesgcm')
    payload = json.loads(plaintext.decode('utf-8'))
    if not isinstance(payload, dict):
        raise ValueError('Invalid payload')
    return payload
