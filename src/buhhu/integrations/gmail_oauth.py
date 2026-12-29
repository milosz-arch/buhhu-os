"""Local desktop OAuth with Google's library and Windows-user DPAPI storage.

Requests Gmail read-only only. Profile verification never lists or reads mail.
No tokens, authorization URLs, callback codes or provider exceptions are printed.
"""
import argparse
import json
from pathlib import Path
import re

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow

from .gmail_reader import GmailReader
from .windows_token import _atomic_write, _transform

SCOPE = 'https://www.googleapis.com/auth/gmail.readonly'
TOKEN_URI = 'https://oauth2.googleapis.com/token'
TOKEN_PATH = Path(__file__).resolve().parents[3] / '.local' / 'gmail-oauth.win'


class GmailOAuthError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _read_config(path):
    path = Path(path)
    if path.stat().st_size > 65536:
        raise GmailOAuthError('client_configuration_too_large')
    config = json.loads(path.read_text(encoding='utf-8-sig'))
    installed = config.get('installed') if type(config) is dict else None
    if type(installed) is not dict:
        raise GmailOAuthError('desktop_client_required')
    client_id, secret = installed.get('client_id'), installed.get('client_secret')
    if (type(client_id) is not str or len(client_id) > 500
            or not re.fullmatch(r'[A-Za-z0-9_-]+\.apps\.googleusercontent\.com', client_id)
            or type(secret) is not str or not 1 <= len(secret) <= 500
            or any(ord(c) < 33 or ord(c) > 126 for c in secret)
            or installed.get('token_uri') != TOKEN_URI
            or type(installed.get('auth_uri')) is not str
            or installed.get('auth_uri') not in {'https://accounts.google.com/o/oauth2/auth',
                                                'https://accounts.google.com/o/oauth2/v2/auth'}):
        raise GmailOAuthError('invalid_google_client_configuration')
    # Ignore optional/custom endpoints and credential fields from the input.
    return {'installed': {'client_id': client_id, 'client_secret': secret,
            'token_uri': TOKEN_URI, 'auth_uri': installed['auth_uri'],
            'redirect_uris': ['http://localhost']}}


def _check_scope(value):
    if type(value) is str:
        value = value.split()
    if type(value) not in (list, tuple) or any(type(v) is not str for v in value) or set(value) != {SCOPE}:
        raise GmailOAuthError('readonly_scope_not_verified')


def _identity(credentials, expected_email):
    reader = GmailReader(credentials.token, expected_email=expected_email, query='in:anywhere')
    return reader.verify_mailbox()  # Does not use the configured query or read messages.


def _save(credentials, expected_email, path):
    identity = _identity(credentials, expected_email)
    if not credentials.refresh_token:
        raise GmailOAuthError('persistent_access_not_granted')
    info = json.loads(credentials.to_json())
    info['scopes'] = [SCOPE]
    payload = json.dumps({'mailbox': identity, 'granted_scope': SCOPE,
                          'credentials': info}).encode('utf-8')
    if len(payload) > 65536:
        raise GmailOAuthError('credential_payload_too_large')
    _atomic_write(Path(path), _transform(payload))
    return {'provider': 'gmail', 'ready': True, 'status': 'gmail_identity_verified',
            'read_only': True, 'persistent_storage': 'windows_dpapi',
            'mail_read': False, 'polling_enabled': False}


def connect_gmail(client_file, *, expected_email, path=TOKEN_PATH):
    config = _read_config(client_file)
    # Validate the expected identity before opening a browser or local listener.
    GmailReader('configuration-check', expected_email=expected_email, query='in:anywhere')
    flow = InstalledAppFlow.from_client_config(config, scopes=[SCOPE],
                                               autogenerate_code_verifier=True)
    credentials = flow.run_local_server(host='127.0.0.1', bind_addr='127.0.0.1', port=0,
        timeout_seconds=300, authorization_prompt_message=None,
        success_message='Zgoda Google odebrana. Wróć do aplikacji; trwa sprawdzanie tożsamości skrzynki.',
        login_hint=expected_email, prompt='consent', access_type='offline')
    _check_scope(credentials.granted_scopes)
    return _save(credentials, expected_email, path)


def load_gmail_credentials(*, expected_email, path=TOKEN_PATH):
    path = Path(path)
    if path.stat().st_size > 65536:
        raise GmailOAuthError('credential_payload_too_large')
    saved = json.loads(_transform(path.read_bytes(), decrypt=True))
    if (type(saved) is not dict or saved.get('mailbox') != expected_email.casefold()
            or saved.get('granted_scope') != SCOPE or type(saved.get('credentials')) is not dict):
        raise GmailOAuthError('saved_identity_or_scope_mismatch')
    info = saved['credentials']
    _check_scope(info.get('scopes'))
    if info.get('token_uri') != TOKEN_URI:
        raise GmailOAuthError('invalid_token_endpoint')
    credentials = Credentials.from_authorized_user_info(info, scopes=[SCOPE])
    if not credentials.valid:
        # Google's token refresh is kept inside its maintained library. Force
        # bounded HTTP waits; never refresh inside a database transaction.
        request = Request()

        def bounded_request(*args, **kwargs):
            kwargs['timeout'] = 10
            return request(*args, **kwargs)

        credentials.refresh(bounded_request)
        if credentials.granted_scopes is not None:
            _check_scope(credentials.granted_scopes)
        _save(credentials, expected_email, path)
    else:
        _identity(credentials, expected_email)
    return credentials


def main(argv=None):
    parser = argparse.ArgumentParser(description='Connect local Gmail read-only via desktop OAuth')
    parser.add_argument('--client-file', help='Downloaded Google Desktop OAuth client JSON; never a token')
    parser.add_argument('--email', required=True)
    parser.add_argument('--check', action='store_true', help='Verify saved identity only; reads no mail')
    args = parser.parse_args(argv)
    try:
        if args.check:
            load_gmail_credentials(expected_email=args.email)
            result = {'provider': 'gmail', 'ready': True, 'status': 'saved_identity_verified', 'mail_read': False}
        elif args.client_file:
            result = connect_gmail(args.client_file, expected_email=args.email)
        else:
            result = {'provider': 'gmail', 'ready': False, 'status': 'desktop_client_file_required'}
    except Exception:
        # OAuth/HTTP errors can contain codes, tokens or callback URLs.
        result = {'provider': 'gmail', 'ready': False, 'status': 'connection_not_verified'}
    print(json.dumps(result, sort_keys=True))
    return 0 if result['ready'] else 2


if __name__ == '__main__':
    raise SystemExit(main())
