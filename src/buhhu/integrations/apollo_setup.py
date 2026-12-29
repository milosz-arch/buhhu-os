"""Owner-entered Apollo key setup using the existing Windows DPAPI boundary."""

import argparse
import json

from .apollo import check_apollo, inspect_apollo_configuration, expected_apollo_email
from .windows_token import TOKEN_PATH, _transform, _atomic_write, setup_window

APOLLO_KEY_PATH = TOKEN_PATH.parent / 'apollo-key.win'
APOLLO_RESULT_PATH = TOKEN_PATH.parent / 'apollo-last-check.json'


def store_apollo_key(key, expected_email=None, *, path=APOLLO_KEY_PATH):
    expected_email = expected_apollo_email(expected_email)
    if not expected_email:
        return {'provider': 'apollo', 'ready': False, 'status': 'not_configured'}
    result = check_apollo(key, expected_email)
    if result.get('ready') is not True or result.get('status') != 'identity_verified':
        return result
    payload = json.dumps({'provider': 'apollo', 'key': key.strip(),
                          'expected_email': expected_email}).encode('utf-8')
    _atomic_write(path, _transform(payload))
    return dict(result, credential_storage='saved_windows_dpapi')


def check_saved_apollo(expected_email=None, *, path=APOLLO_KEY_PATH, read_config=False):
    expected_email = expected_apollo_email(expected_email)
    if not expected_email:
        return {'provider': 'apollo', 'ready': False, 'status': 'not_configured'}
    try:
        if path.stat().st_size > 65536:
            raise ValueError('Invalid key file size')
        payload = json.loads(_transform(path.read_bytes(), decrypt=True))
        if not isinstance(payload, dict) or payload.get('provider') != 'apollo':
            raise ValueError('Wrong provider')
        if payload.get('expected_email') != expected_email or not isinstance(payload.get('key'), str):
            raise ValueError('Wrong identity')
        if read_config:
            return inspect_apollo_configuration(payload['key'], expected_email)
        return check_apollo(payload['key'], expected_email)
    except (OSError, ValueError, UnicodeError):
        return {'provider': 'apollo', 'ready': False, 'status': 'saved_credential_unavailable'}


def main():
    parser = argparse.ArgumentParser(description='Local Apollo API key setup; identity check only')
    commands = parser.add_mutually_exclusive_group()
    commands.add_argument('--check', action='store_true')
    commands.add_argument('--config', action='store_true', help='Read mailbox, schedule and credit configuration only')
    parser.add_argument('--email', help='Expected Apollo account email (or BUHHU_APOLLO_EXPECTED_EMAIL)')
    args = parser.parse_args()
    expected_email = expected_apollo_email(args.email)
    if not expected_email:
        print(json.dumps({'provider': 'apollo', 'ready': False, 'status': 'not_configured'}))
        return 2
    if args.check or args.config:
        result = check_saved_apollo(expected_email, read_config=args.config)
        print(json.dumps(result, sort_keys=True))
        return 0 if result['ready'] else 2
    return setup_window(provider='apollo', title='Indavio - podłączenie Apollo',
                        label='Klucz Apollo BD — test konta ' + expected_email,
                        store=lambda key: store_apollo_key(key, expected_email), result_path=APOLLO_RESULT_PATH,
                        success_text='Gotowe: konto Apollo potwierdzone. Klucz zapisany i zaszyfrowany.')


if __name__ == '__main__':
    raise SystemExit(main())
