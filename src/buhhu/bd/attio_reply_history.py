"""Existing owner takeover audit → one durable claim → append-only CRM history.

Audit events are the execution ledger; there is no second business queue or
approval. A lost/uncertain write is never automatically retried.
"""
import re
from dataclasses import asdict

from ..core import Conflict, Forbidden, InvalidInput, NotFound
from ..db import connect
from ..integrations.attio_notes import NoteNotDispatched, NoteReceipt
from ..integrations.attio_records import AttioRecordError, _uuid
from .apollo_recipient_policy import ApolloRecipientPolicy, digest

_SAFE_ERRORS = {'workspace_unverified', 'missing_note_scope', 'record_identity_mismatch',
    'invalid_record_response', 'invalid_response', 'transport_failed', 'unauthorized',
    'forbidden', 'rate_limited', 'provider_error', 'note_receipt_unverified',
    'response_too_large', 'unverified_write_outcome', 'credential_unavailable',
    'writes_disabled', 'invalid_note_content', 'not_dispatched'}


class NoteLedger:
    """Claim → one POST → outcome, stored in Core audit events.

    `not_dispatched` proves no POST was attempted. Only an explicit owner action
    (`retry=True`) may then claim again; replays and uncertain writes never do.
    """
    CLAIM_KIND = OUTCOME_KIND = LOCK_PREFIX = None
    CLAIM_REASON = 'Append-only history write claimed; never automatically retried'
    OUTCOME_REASON = 'CRM history write outcome; no sending or global stop authority'
    MAX_CLAIMS = 50

    def __init__(self, policy):
        if not isinstance(policy, ApolloRecipientPolicy):
            raise InvalidInput('Verified recipient policy required')
        self.policy = policy
        self.tasks = policy.tasks

    def _claims(self, conn, target):
        rows = conn.execute("""SELECT * FROM audit_events WHERE kind=%s
            AND details->>'source_event_id'=%s AND details->>'workspace_id'=%s
            ORDER BY id LIMIT %s""", (self.CLAIM_KIND, target['source_event_id'], target['workspace_id'],
                                      self.MAX_CLAIMS + 1)).fetchall()
        for row in rows:
            if row['details'].get('target_sha256') != digest(target) or row['details'].get('target') != target:
                raise Conflict('CRM history claim integrity mismatch')
        return rows

    def _outcome(self, conn, claim, target):
        outcome = conn.execute("""SELECT details FROM audit_events WHERE kind=%s AND details->>'claim_id'=%s
            ORDER BY id LIMIT 2""", (self.OUTCOME_KIND, str(claim['id']))).fetchall()
        if len(outcome) > 1:
            raise Conflict('Conflicting CRM history outcomes')
        if not outcome:
            return 'attempting', None, None
        result = outcome[0]['details']
        if result.get('target_sha256') != digest(target) or result.get('status') not in ('created', 'uncertain', 'not_dispatched'):
            raise Conflict('CRM history outcome integrity mismatch')
        status, receipt, error_code = result['status'], result.get('receipt'), result.get('error_code')
        if error_code is not None and (type(error_code) is not str or error_code not in _SAFE_ERRORS):
            raise Conflict('Invalid CRM history outcome code')
        if status == 'created':
            if (type(receipt) is not dict or set(receipt) != {'workspace_id', 'parent_record_id', 'note_id'}
                    or receipt['workspace_id'] != target['workspace_id']
                    or receipt['parent_record_id'] != target['parent_record_id']):
                raise Conflict('CRM history receipt integrity mismatch')
            _uuid(receipt['note_id'])
        elif receipt is not None:
            raise Conflict('Uncertain CRM history cannot claim a receipt')
        return status, receipt, error_code

    def _context(self, conn, target):
        status, receipt, error_code = 'not_recorded', None, None
        claims = self._claims(conn, target)
        for index, claim in enumerate(claims):
            status, receipt, error_code = self._outcome(conn, claim, target)
            # A later claim is only legitimate after a proven non-dispatch.
            if status != 'not_dispatched' and index != len(claims) - 1:
                raise Conflict('CRM history claim sequence integrity mismatch')
        return dict(target=target, target_sha256=digest(target), status=status, receipt=receipt,
                    error_code=error_code, retry_allowed=status == 'not_dispatched' and len(claims) < self.MAX_CLAIMS)

    def _write(self, actor, load_target, expected_target_sha256, writer_factory, retry):
        if (type(expected_target_sha256) is not str
                or not re.fullmatch(r'[0-9a-f]{64}', expected_target_sha256)
                or not callable(writer_factory) or type(retry) is not bool):
            raise InvalidInput('Exact CRM history target and writer required')
        with connect(self.tasks.database_url) as conn:
            target = load_target(conn)
            conn.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,0))',
                         (self.LOCK_PREFIX + target['workspace_id'] + ':' + target['source_event_id'],))
            # Re-read after the claim lock; no DB locks are held across HTTP.
            target = load_target(conn)
            if digest(target) != expected_target_sha256:
                raise Conflict('CRM history target changed')
            current = self._context(conn, target)
            if current['status'] != 'not_recorded' and not (retry and current['retry_allowed']):
                return
            self.tasks.using(conn)._event(conn, actor, self.CLAIM_KIND, None, 'attempting', self.CLAIM_REASON,
                details=dict(source_event_id=target['source_event_id'], workspace_id=target['workspace_id'],
                             target=target, target_sha256=expected_target_sha256))
            claim_id = str(self._claims(conn, target)[-1]['id'])
        receipt = None
        status = 'uncertain'
        error_code = None
        try:
            try:
                writer = writer_factory(target)
            except Exception as exc:
                # Building the writer loads credentials and performs no provider write.
                raise NoteNotDispatched(exc.code if isinstance(exc, AttioRecordError) else 'credential_unavailable') from None
            observed = writer.append_note(**{key: target[key] for key in
                ('parent_record_id', 'expected_email', 'title', 'content')})
            if (not isinstance(observed, NoteReceipt) or observed.workspace_id != target['workspace_id']
                    or observed.parent_record_id != target['parent_record_id']):
                raise AttioRecordError('note_receipt_unverified', uncertain=True)
            _uuid(observed.note_id)
            receipt = asdict(observed)
            status = 'created'
        except NoteNotDispatched as exc:
            status = 'not_dispatched'
            error_code = exc.code if type(exc.code) is str and exc.code in _SAFE_ERRORS else 'not_dispatched'
        except Exception as exc:
            # Preserve only bounded technical status, never provider payloads/errors.
            error_code = (exc.code if isinstance(exc, AttioRecordError) and type(exc.code) is str and exc.code in _SAFE_ERRORS
                          else 'unverified_write_outcome')
        with connect(self.tasks.database_url) as conn:
            self.tasks.using(conn)._event(conn, actor, self.OUTCOME_KIND, 'attempting', status, self.OUTCOME_REASON,
                details=dict(claim_id=claim_id, target_sha256=expected_target_sha256,
                             status=status, receipt=receipt, error_code=error_code))


class AttioReplyHistory(NoteLedger):
    CLAIM_KIND = 'attio_reply_note_claimed'
    OUTCOME_KIND = 'attio_reply_note_outcome'
    LOCK_PREFIX = 'attio-reply-note:'

    def _target(self, conn, actor, event_key):
        self.tasks._owner(actor)
        if type(event_key) is not str or not re.fullmatch(r'gmail-inbound:[0-9a-f]{64}', event_key):
            raise InvalidInput('Invalid inbound event')
        rows = conn.execute("""SELECT * FROM audit_events
            WHERE kind='apollo_reply_human_takeover' AND details->>'event_key'=%s
            AND details->>'workspace_id'=%s ORDER BY id LIMIT 2""",
            (event_key, self.policy.workspace_id)).fetchall()
        if not rows:
            raise NotFound('Recorded owner takeover required')
        if len(rows) != 1 or rows[0]['actor'] != actor.label or rows[0]['next_state'] != 'human_owned':
            raise Forbidden('Unambiguous owner receipt required')
        event = rows[0]
        details = event['details']
        for key in ('route_fingerprint', 'raw_sha256'):
            if type(details.get(key)) is not str or not re.fullmatch(r'[0-9a-f]{64}', details[key]):
                raise Forbidden('Invalid takeover receipt')
        binding = conn.execute("""SELECT b.*, r.snapshot, r.digest, r.source_task_id
            FROM apollo_review_recipients b JOIN apollo_draft_reviews r ON r.id=b.review_id
            WHERE b.review_id=%s""", (details.get('review_id'),)).fetchone()
        if (not binding or binding['person_sync_key'] != details.get('person_sync_key')
                or binding['review_digest'] != binding['digest']
                or digest(binding['snapshot']) != binding['digest']):
            raise Forbidden('Exact historical recipient binding required')
        controls = conn.execute('SELECT * FROM apollo_recipient_controls WHERE person_sync_key=%s',
            (binding['person_sync_key'],)).fetchone()
        if not controls or str(controls['workspace_id']) != self.policy.workspace_id:
            raise Forbidden('Verified recipient controls required')
        company, person = self.policy._identities(conn, controls['company_sync_key'], binding['person_sync_key'])
        if (str(controls['person_record_id']) != person['receipt']['record_id']
                or person['source_task_id'] != binding['source_task_id']
                or person['natural_key'] != binding['snapshot']['expectation']['recipient']):
            raise Forbidden('Historical recipient identity mismatch')
        # This describes the historical decision, not the current conversation state.
        # JSON quoting prevents a multiline reason from impersonating other fields.
        import json
        content = ('Historyczny zapis decyzji operatora Buhhu BD.\n'
            'Decyzja: przejęcie rozmowy przez człowieka.\n'
            'Data decyzji: ' + event['recorded_at'].isoformat() + '\n'
            'Powód (cytowany): ' + json.dumps(event['reason'], ensure_ascii=False) + '\n'
            'Review: ' + str(binding['review_id']) + '\nŹródło: ' + event_key + '\n'
            'Stan lokalny w momencie decyzji: human_owned.\n'
            'Ta notatka nie potwierdza zakończenia sekwencji ani cofnięcia wiadomości w Apollo.')
        target = dict(source_event_id=str(event['id']), event_key=event_key,
            source_fingerprint=details['route_fingerprint'], raw_sha256=details['raw_sha256'],
            workspace_id=self.policy.workspace_id,
            object_ids={'people': str(person['object_id']), 'companies': str(company['object_id'])},
            parent_record_id=person['receipt']['record_id'], expected_email=person['natural_key'],
            title='Buhhu BD — przejęcie rozmowy', content=content)
        from ..integrations.attio_notes import _arguments
        _arguments(**{key: target[key] for key in ('parent_record_id', 'expected_email', 'title', 'content')})
        return target

    def context(self, actor, *, event_key):
        self.tasks._owner(actor)
        with connect(self.tasks.database_url) as conn:
            conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
            return self._context(conn, self._target(conn, actor, event_key))

    def run_once(self, actor, *, event_key, expected_target_sha256, writer_factory, retry=False):
        self.tasks._owner(actor)
        self._write(actor, lambda conn: self._target(conn, actor, event_key),
                    expected_target_sha256, writer_factory, retry)
        return self.context(actor, event_key=event_key)
