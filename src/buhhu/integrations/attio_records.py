"""Bounded Attio record access; preserve existing records rather than upserting.

This low-level client does not establish research provenance, lawful contact,
field ownership or durable reconciliation. Writes are disabled by default.
"""
from dataclasses import dataclass
import http.client
import json
import re
from uuid import UUID

from .attio_record_schema import inspect_record_schema


class AttioRecordError(ValueError):
    def __init__(self, code, *, uncertain=False):
        self.code = code
        self.uncertain = uncertain
        super().__init__(code)


@dataclass(frozen=True)
class RecordReceipt:
    object_slug: str
    workspace_id: str
    object_id: str
    record_id: str
    created: bool


def _uuid(value):
    if type(value) is not str:
        raise AttioRecordError('invalid_record_identity')
    try:
        return str(UUID(value))
    except ValueError:
        raise AttioRecordError('invalid_record_identity') from None


def _text(value, maximum=500):
    if (type(value) is not str or not value or len(value) > maximum
            or value != value.strip() or any(ord(c) < 32 or ord(c) == 127 for c in value)):
        raise AttioRecordError('invalid_input')
    return value


def _domain(value):
    value = _text(value, 253)
    if not value.isascii() or value != value.lower() or '.' not in value:
        raise AttioRecordError('noncanonical_domain')
    if any(not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', label)
           for label in value.split('.')):
        raise AttioRecordError('noncanonical_domain')
    return value


def _email(value):
    value = _text(value, 254)
    if not value.isascii() or value.count('@') != 1:
        raise AttioRecordError('invalid_email')
    local, domain = value.split('@')
    if (len(local) > 64 or not re.fullmatch(r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~.-]+", local)
            or local.startswith('.') or local.endswith('.') or '..' in local):
        raise AttioRecordError('unsupported_email_format')
    _domain(domain)
    return value


def _unique_json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate_json_field')
        result[key] = value
    return result


class AttioRecords:
    def __init__(self, token, *, workspace_slug, workspace_id, object_ids,
                 allow_writes=False):
        self._token = _text(token, 8192)
        if not self._token.isascii() or any(c.isspace() for c in self._token):
            raise AttioRecordError('invalid_configuration')
        self.workspace_slug = _text(workspace_slug, 200)
        self.workspace_id = _uuid(workspace_id)
        if type(object_ids) is not dict or set(object_ids) != {'companies', 'people'}:
            raise AttioRecordError('invalid_configuration')
        self.object_ids = {key: _uuid(value) for key, value in object_ids.items()}
        if type(allow_writes) is not bool:
            raise AttioRecordError('invalid_configuration')
        self.allow_writes = allow_writes

    def _request(self, method, path, body=None, *, mutation=False):
        conn = None
        try:
            data = None if body is None else json.dumps(body, ensure_ascii=True).encode('utf-8')
            conn = http.client.HTTPSConnection('api.attio.com', timeout=10)
            conn.request(method, path, body=data, headers={
                'Authorization': 'Bearer ' + self._token,
                'Accept': 'application/json', 'Content-Type': 'application/json'})
            response = conn.getresponse()
            if not 200 <= response.status < 300:
                code = {401: 'unauthorized', 403: 'forbidden', 409: 'identity_conflict',
                        429: 'rate_limited'}.get(response.status, 'provider_error')
                raise AttioRecordError(code, uncertain=mutation and (response.status >= 500 or response.status in (408, 429)))
            raw = response.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024:
                raise AttioRecordError('response_too_large', uncertain=mutation)
            try:
                result = json.loads(raw, object_pairs_hook=_unique_json_object)
            except (ValueError, UnicodeError, RecursionError):
                raise AttioRecordError('invalid_response', uncertain=mutation) from None
            if type(result) is not dict:
                raise AttioRecordError('invalid_response', uncertain=mutation)
            return result
        except (OSError, http.client.HTTPException):
            raise AttioRecordError('transport_failed', uncertain=mutation) from None
        finally:
            if conn is not None:
                conn.close()

    def _verify(self, *, write=False):
        identity = self._request('GET', '/v2/self')
        if (identity.get('active') is not True or identity.get('workspace_slug') != self.workspace_slug
                or identity.get('workspace_id') != self.workspace_id):
            raise AttioRecordError('workspace_unverified')
        scope = identity.get('scope')
        if type(scope) is not str:
            raise AttioRecordError('invalid_response')
        granted = set(scope.split())
        if not granted & {'object_configuration:read', 'object_configuration:read-write'}:
            raise AttioRecordError('missing_object_scope')
        if not granted & {'record_permission:read', 'record_permission:read-write'}:
            raise AttioRecordError('missing_record_scope')
        if write:
            if not self.allow_writes:
                raise AttioRecordError('writes_disabled')
            metadata = {}
            for obj in ('companies', 'people'):
                metadata[obj] = self._request('GET', '/v2/objects/' + obj + '/attributes').get('data')
            if not inspect_record_schema(scope, metadata)['ready']:
                raise AttioRecordError('record_schema_or_scope_blocked')

    def _receipt(self, obj, record, *, created=False):
        try:
            identity = record['id']
            workspace, object_id, record_id = (_uuid(identity[k]) for k in
                                              ('workspace_id', 'object_id', 'record_id'))
            if workspace != self.workspace_id or object_id != self.object_ids[obj]:
                raise AttioRecordError('record_identity_mismatch')
            if type(record.get('values')) is not dict:
                raise AttioRecordError('invalid_record_response')
            return RecordReceipt(obj, workspace, object_id, record_id, created)
        except (KeyError, TypeError):
            raise AttioRecordError('invalid_record_response') from None

    def _find(self, obj, attribute, value):
        self._verify()
        result = self._request('POST', '/v2/objects/' + obj + '/records/query',
                               {'filter': {attribute: value}, 'limit': 2, 'offset': 0})
        records = result.get('data')
        if type(records) is not list or len(records) > 2:
            raise AttioRecordError('invalid_record_response')
        if len(records) > 1:
            raise AttioRecordError('ambiguous_identity')
        if not records:
            return None
        receipt = self._receipt(obj, records[0])
        values = records[0]['values'].get(attribute)
        key = 'domain' if obj == 'companies' else 'email_address'
        if (type(values) is not list or not values or any(type(v) is not dict for v in values)
                or not any(v.get(key) == value for v in values)):
            raise AttioRecordError('record_identity_mismatch')
        return receipt

    def find_company(self, domain):
        return self._find('companies', 'domains', _domain(domain))

    def find_person(self, email):
        return self._find('people', 'email_addresses', _email(email))

    def create_company(self, *, domain, name):
        domain, name = _domain(domain), _text(name)
        return self._create('companies', {'domains': [{'domain': domain}], 'name': name},
                            'domains', 'domain', domain)

    def create_person(self, *, email, first_name, last_name, full_name, company_record_id):
        email = _email(email)
        first_name, last_name, full_name = (_text(v) for v in (first_name, last_name, full_name))
        company_record_id = _uuid(company_record_id)
        self._verify()
        company = self._request('GET', '/v2/objects/companies/records/' + company_record_id).get('data')
        receipt = self._receipt('companies', company)
        if receipt.record_id != company_record_id:
            raise AttioRecordError('record_identity_mismatch')
        return self._create('people', {
            'email_addresses': [{'email_address': email}],
            'name': {'first_name': first_name, 'last_name': last_name, 'full_name': full_name},
            'company': [{'target_object': 'companies', 'target_record_id': company_record_id}]},
            'email_addresses', 'email_address', email)

    def _create(self, obj, values, identity_field, identity_key, identity_value):
        self._verify(write=True)
        response = self._request('POST', '/v2/objects/' + obj + '/records',
                                 {'data': {'values': values}}, mutation=True)
        try:
            receipt = self._receipt(obj, response.get('data'), created=True)
            returned = response['data']['values'].get(identity_field)
            if type(returned) is not list or not any(type(v) is dict and v.get(identity_key) == identity_value for v in returned):
                raise AttioRecordError('record_identity_mismatch')
            return receipt
        except AttioRecordError as exc:
            # Provider may have committed even if its returned receipt is invalid.
            raise AttioRecordError(exc.code, uncertain=True) from None
