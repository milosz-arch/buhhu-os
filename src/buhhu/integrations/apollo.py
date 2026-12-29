"""Explicit, read-only Apollo account identity check; never searches prospects."""

import http.client
import json
import os


def expected_apollo_email(value=None):
    """Resolve an explicitly selected owner account; no bundled identity."""
    return (os.environ.get('BUHHU_APOLLO_EXPECTED_EMAIL', '') if value is None else value).strip()


def check_apollo(key, expected_email=None):
    expected_email = expected_apollo_email(expected_email)
    key = key.strip()
    if not key or not expected_email:
        return {'provider': 'apollo', 'ready': False, 'status': 'not_configured'}
    if any(ord(c) < 33 or ord(c) > 126 for c in key):
        return {'provider': 'apollo', 'ready': False, 'status': 'invalid_configuration'}
    connection = None
    try:
        connection = http.client.HTTPSConnection('api.apollo.io', timeout=10)
        connection.request('GET', '/api/v1/users/api_profile', headers={
            'x-api-key': key, 'Accept': 'application/json',
        })
        response = connection.getresponse()
        if response.status != 200:
            status = {401: 'unauthorized', 403: 'forbidden', 429: 'rate_limited'}.get(
                response.status, 'provider_error')
            return {'provider': 'apollo', 'ready': False, 'status': status,
                    'http_status': response.status}
        body = response.read(65537)
        if len(body) > 65536:
            raise ValueError('Oversized profile')
        data = json.loads(body)
        if not isinstance(data, dict):
            raise ValueError('Invalid profile')
        email = data.get('email')
        if not isinstance(email, str) or email.strip().lower() != expected_email.strip().lower():
            return {'provider': 'apollo', 'ready': False, 'status': 'account_unverified'}
        if not all(isinstance(data.get(field), str) and data[field] for field in ('id', 'team_id')):
            raise ValueError('Missing identity')
        return {'provider': 'apollo', 'ready': True, 'status': 'identity_verified',
                'account_email': email.strip().lower()}
    except (OSError, http.client.HTTPException):
        return {'provider': 'apollo', 'ready': False, 'status': 'connection_failed'}
    except (ValueError, TypeError):
        return {'provider': 'apollo', 'ready': False, 'status': 'invalid_response'}
    finally:
        if connection is not None:
            connection.close()


def _read_configuration_endpoint(key, method, path):
    allowed = {('GET', '/api/v1/email_accounts'),
               ('GET', '/api/v1/emailer_schedules'),
               ('POST', '/api/v1/usage_stats/credit_usage_stats')}
    if (method, path) not in allowed:
        raise ValueError('Not a permitted configuration read')
    connection = None
    try:
        connection = http.client.HTTPSConnection('api.apollo.io', timeout=10)
        headers = {'x-api-key': key.strip(), 'Accept': 'application/json'}
        body = None
        if method == 'POST':
            headers['Content-Type'] = 'application/json'
            body = '{}'
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        if response.status != 200:
            return {'ok': False, 'http_status': response.status}
        raw = response.read(262145)
        if len(raw) > 262144:
            raise ValueError('Oversized configuration')
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError('Invalid configuration')
        return {'ok': True, 'data': data}
    except (OSError, http.client.HTTPException, ValueError, TypeError):
        return {'ok': False}
    finally:
        if connection is not None:
            connection.close()


def inspect_apollo_configuration(key, expected_email=None):
    expected_email = expected_apollo_email(expected_email)
    identity = check_apollo(key, expected_email)
    if not identity['ready']:
        return identity
    endpoints = [('mailboxes', 'GET', '/api/v1/email_accounts'),
                 ('schedules', 'GET', '/api/v1/emailer_schedules'),
                 ('credits', 'POST', '/api/v1/usage_stats/credit_usage_stats')]
    results = {}
    for name, method, path in endpoints:
        result = _read_configuration_endpoint(key, method, path)
        if not result['ok']:
            return {'provider': 'apollo', 'ready': False, 'status': 'configuration_read_failed',
                    'failed_section': name, 'http_status': result.get('http_status'),
                    'send_authorized': False}
        results[name] = result['data']
    try:
        mailboxes = results['mailboxes']['email_accounts']
        schedules = results['schedules']['emailer_schedules']
        credits = results['credits']['credit_usage_stats']['lead_credit']
        if not isinstance(mailboxes, list) or not isinstance(schedules, list) or not isinstance(credits, dict):
            raise ValueError('Invalid configuration collections')
        if any(not isinstance(item, dict) for item in mailboxes + schedules):
            raise ValueError('Invalid configuration entry')
        matches = [item for item in mailboxes if isinstance(item.get('email'), str)
                   and item['email'].lower() == expected_email.lower()]
        sender_connected = len(matches) == 1 and matches[0].get('active') is True and not matches[0].get('revoked_at')
        balance = {field: credits.get(field) for field in ('limit', 'consumed', 'left_over')}
        if any(isinstance(value, bool) or not isinstance(value, (int, float)) for value in balance.values()):
            raise ValueError('Credit balance unknown')
        summary = {'provider': 'apollo', 'ready': bool(sender_connected and schedules),
                   'status': 'configuration_read', 'send_authorized': False,
                   'sender_email': expected_email, 'sender_connected': bool(sender_connected),
                   'matching_mailbox_count': len(matches), 'lead_credits': balance,
                   'schedule_count': len(schedules),
                   'schedule_time_zones': sorted({item['time_zone'] for item in schedules
                                                  if isinstance(item.get('time_zone'), str)})}
        if len(matches) == 1:
            summary['mailbox_active'] = matches[0].get('active') if isinstance(matches[0].get('active'), bool) else None
            summary['mailbox_revoked'] = bool(matches[0].get('revoked_at'))
            for field in ('email_daily_threshold', 'max_outbound_emails_per_hour', 'seconds_delay_between_emails'):
                value = matches[0].get(field)
                if isinstance(value, int) and not isinstance(value, bool):
                    summary[field] = value
        return summary
    except (KeyError, TypeError, ValueError):
        return {'provider': 'apollo', 'ready': False, 'status': 'invalid_configuration_response',
                'send_authorized': False}
