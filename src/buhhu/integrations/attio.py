"""Read-only runtime identity check. Never reads CRM records or writes to Attio."""

import argparse
import getpass
import http.client
import json
import os
import sys
from uuid import UUID


def check_attio(environ=None):
    """Return a bounded, secret-free result; no retries or redirects are followed."""
    env = os.environ if environ is None else environ
    token = env.get("INDAVIO_ATTIO_TOKEN", "").strip()
    expected = env.get("INDAVIO_ATTIO_WORKSPACE_SLUG", "").strip()
    if not token or not expected:
        return {"provider": "attio", "status": "not_configured", "ready": False}
    if any(ord(c) < 33 or ord(c) > 126 for c in token):
        return {"provider": "attio", "status": "invalid_configuration", "ready": False}
    connection = None
    try:
        connection = http.client.HTTPSConnection("api.attio.com", timeout=10)
        connection.request("GET", "/v2/self", headers={
            "Authorization": "Bearer " + token,
            "Accept": "application/json",
        })
        response = connection.getresponse()
        if response.status != 200:
            status = {401: "unauthorized", 403: "forbidden", 429: "rate_limited"}.get(
                response.status, "provider_error")
            return {"provider": "attio", "status": status, "ready": False,
                    "http_status": response.status}
        body = response.read(65537)
        if len(body) > 65536:
            raise ValueError("Response too large")
        data = json.loads(body)
        if not isinstance(data, dict) or not isinstance(data.get("active"), bool):
            raise ValueError("Invalid response")
        if not data["active"]:
            status = "inactive_token"
        elif data.get("workspace_slug") != expected:
            status = "workspace_unverified"
        elif not isinstance(data.get("workspace_id"), str) or not data["workspace_id"]:
            status = "workspace_unverified"
        elif not isinstance(data.get("scope"), str) or not (
            {"object_configuration:read", "object_configuration:read-write"}
            & set(data["scope"].split())
        ):
            status = "missing_object_read_scope"
        else:
            status = "identity_verified"
        return {"provider": "attio", "status": status,
                "ready": status == "identity_verified"}
    except (OSError, http.client.HTTPException):
        return {"provider": "attio", "status": "connection_failed", "ready": False}
    except (ValueError, UnicodeError):
        return {"provider": "attio", "status": "invalid_response", "ready": False}
    finally:
        if connection is not None:
            connection.close()


def read_attio_objects(environ=None):
    """Read object configuration only, after verifying runtime identity."""
    env = os.environ if environ is None else environ
    identity = check_attio(env)
    if not identity['ready']:
        return identity
    connection = None
    try:
        connection = http.client.HTTPSConnection('api.attio.com', timeout=10)
        connection.request('GET', '/v2/objects', headers={
            'Authorization': 'Bearer ' + env['INDAVIO_ATTIO_TOKEN'].strip(),
            'Accept': 'application/json',
        })
        response = connection.getresponse()
        if response.status != 200:
            status = {401: 'unauthorized', 403: 'forbidden', 429: 'rate_limited'}.get(
                response.status, 'provider_error')
            return {'provider': 'attio', 'ready': False, 'status': status,
                    'http_status': response.status}
        body = response.read(65537)
        if len(body) > 65536:
            raise ValueError('Oversized metadata')
        data = json.loads(body)
        if not isinstance(data, dict) or not isinstance(data.get('data'), list):
            raise ValueError('Invalid metadata envelope')
        objects = []
        ids, slugs = set(), set()
        for item in data['data']:
            if not isinstance(item, dict) or not isinstance(item.get('id'), dict):
                raise ValueError('Invalid object metadata')
            object_id = str(UUID(item['id']['object_id']))
            UUID(item['id']['workspace_id'])
            values = [item.get(key) for key in ('api_slug', 'singular_noun', 'plural_noun')]
            if any(not isinstance(value, str) or not value or len(value) > 200 for value in values):
                raise ValueError('Missing object labels')
            slug, singular, plural = values
            if object_id in ids or slug in slugs:
                raise ValueError('Ambiguous objects')
            ids.add(object_id)
            slugs.add(slug)
            objects.append({'object_id': object_id, 'api_slug': slug,
                            'singular_noun': singular, 'plural_noun': plural})
        ready = {'companies', 'people'} <= slugs
        return {'provider': 'attio', 'ready': ready,
                'status': 'object_metadata_verified' if ready else 'required_objects_missing',
                'objects': sorted(objects, key=lambda item: item['api_slug'])}
    except (OSError, http.client.HTTPException):
        return {'provider': 'attio', 'ready': False, 'status': 'connection_failed'}
    except (ValueError, TypeError, KeyError, AttributeError):
        return {'provider': 'attio', 'ready': False, 'status': 'invalid_response'}
    finally:
        if connection is not None:
            connection.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description="Read-only Attio workspace identity check")
    parser.add_argument("--prompt", action="store_true", help="Read token using hidden terminal input")
    parser.add_argument("--workspace", help="Expected workspace slug (or INDAVIO_ATTIO_WORKSPACE_SLUG)")
    args = parser.parse_args(argv)
    env = dict(os.environ)
    if args.workspace is not None:
        env["INDAVIO_ATTIO_WORKSPACE_SLUG"] = args.workspace
    if args.prompt:
        if not sys.stdin.isatty():
            print(json.dumps({"provider": "attio", "status": "interactive_terminal_required", "ready": False}))
            return 2
        if not env.get("INDAVIO_ATTIO_WORKSPACE_SLUG", "").strip():
            print(json.dumps({"provider": "attio", "status": "not_configured", "ready": False}))
            return 2
        try:
            env["INDAVIO_ATTIO_TOKEN"] = getpass.getpass("Attio token (hidden; never paste into chat): ")
        except (EOFError, KeyboardInterrupt):
            print(json.dumps({"provider": "attio", "status": "cancelled", "ready": False}))
            return 2
    result = check_attio(env)
    print(json.dumps(result, sort_keys=True))
    return 0 if result["ready"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
