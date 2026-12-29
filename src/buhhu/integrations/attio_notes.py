"""Fixed-host, append-only Attio notes access.

The caller must claim writes durably before invoking append_note. This client
does not retry, classify replies, change records, or establish event provenance.
"""
from dataclasses import dataclass

from .attio_records import AttioRecords, AttioRecordError, _uuid, _email, _text


@dataclass(frozen=True)
class NoteReceipt:
    workspace_id: str
    note_id: str
    parent_record_id: str


class NoteNotDispatched(AttioRecordError):
    """Failed before POST /v2/notes was attempted: proven no note was created."""


def _arguments(parent_record_id, expected_email, title, content):
    parent_record_id = _uuid(parent_record_id)
    expected_email = _email(expected_email)
    title = _text(title, 200)
    if (type(content) is not str or not content.strip() or len(content) > 20000
            or any((ord(c) < 32 and c != '\n') or ord(c) == 127 for c in content)):
        raise AttioRecordError('invalid_note_content')
    return parent_record_id, expected_email, title, content


class AttioNotes:
    def __init__(self, token, *, workspace_slug, workspace_id, object_ids,
                 allow_writes=False, allow_reads=False):
        if type(allow_reads) is not bool or type(allow_writes) is not bool:
            raise AttioRecordError('invalid_configuration')
        self._records = AttioRecords(token, workspace_slug=workspace_slug,
            workspace_id=workspace_id, object_ids=object_ids, allow_writes=False)
        self.allow_writes = allow_writes
        self.allow_reads = allow_reads

    def _verify_parent(self, parent_record_id, expected_email, *, write):
        records = self._records
        profile = records._request('GET', '/v2/self')
        if (type(profile) is not dict or profile.get('active') is not True
                or profile.get('workspace_slug') != records.workspace_slug
                or profile.get('workspace_id') != records.workspace_id):
            raise AttioRecordError('workspace_unverified')
        scope = profile.get('scope')
        if type(scope) is not str:
            raise AttioRecordError('invalid_response')
        granted = set(scope.split())
        required_note = {'note:read-write'} if write else {'note:read', 'note:read-write'}
        if (not granted & required_note
                or not granted & {'object_configuration:read', 'object_configuration:read-write'}
                or not granted & {'record_permission:read', 'record_permission:read-write'}):
            raise AttioRecordError('missing_note_scope')
        result = records._request('GET', '/v2/objects/people/records/' + parent_record_id)
        record = result.get('data') if type(result) is dict else None
        if type(record) is not dict:
            raise AttioRecordError('invalid_record_response')
        receipt = records._receipt('people', record)
        if receipt.record_id != parent_record_id:
            raise AttioRecordError('record_identity_mismatch')
        emails = record['values'].get('email_addresses')
        if type(emails) is not list or not emails or any(type(v) is not dict for v in emails):
            raise AttioRecordError('record_identity_mismatch')
        if not any(v.get('email_address') == expected_email for v in emails):
            raise AttioRecordError('record_identity_mismatch')

    def _receipt(self, result, parent_record_id, title, content, *, mutation):
        try:
            data = result['data']
            workspace = _uuid(data['id']['workspace_id'])
            note_id = _uuid(data['id']['note_id'])
            if (workspace != self._records.workspace_id
                    or data['parent_object'] not in ('people', self._records.object_ids['people'])
                    or _uuid(data['parent_record_id']) != parent_record_id
                    or data['title'] != title or data['content_plaintext'] != content):
                raise AttioRecordError('note_receipt_mismatch')
            return NoteReceipt(workspace, note_id, parent_record_id)
        except (KeyError, TypeError, AttioRecordError):
            raise AttioRecordError('note_receipt_unverified', uncertain=mutation) from None

    def append_note(self, *, parent_record_id, expected_email, title, content):
        try:
            parent_record_id, expected_email, title, content = _arguments(
                parent_record_id, expected_email, title, content)
            if not self.allow_writes:
                raise AttioRecordError('writes_disabled')
            self._verify_parent(parent_record_id, expected_email, write=True)
        except AttioRecordError as exc:
            raise NoteNotDispatched(exc.code) from None
        except Exception:
            raise NoteNotDispatched('invalid_response') from None
        result = self._records._request('POST', '/v2/notes', {'data': {
            'parent_object': 'people', 'parent_record_id': parent_record_id,
            'title': title, 'format': 'plaintext', 'content': content}}, mutation=True)
        return self._receipt(result, parent_record_id, title, content, mutation=True)

    def read_note(self, *, note_id, parent_record_id, expected_email, title, content):
        note_id = _uuid(note_id)
        parent_record_id, expected_email, title, content = _arguments(
            parent_record_id, expected_email, title, content)
        if not self.allow_reads:
            raise AttioRecordError('reads_disabled')
        self._verify_parent(parent_record_id, expected_email, write=False)
        result = self._records._request('GET', '/v2/notes/' + note_id)
        receipt = self._receipt(result, parent_record_id, title, content, mutation=False)
        if receipt.note_id != note_id:
            raise AttioRecordError('note_receipt_unverified')
        return receipt
