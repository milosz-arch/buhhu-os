"""Owner-only draft intake. No sending, enrollment, activation or credential discovery.

The transport factory is invoked only after local controls/identities are checked.
Production wiring must use FixedHostOutreachTransport; an arbitrary injected fake
is not authenticated by this service. HTTP is outside database transactions.
Reviews/bindings use the existing services; a partial failure remains uncertain
and never creates another provider draft on replay.
"""
from copy import deepcopy
import re

from ..core import Conflict, Forbidden, InvalidInput, task_uuid
from ..db import connect
from ..integrations.apollo_draft_check import DraftExpectation, check_draft
from ..integrations.apollo_mail_transport import ApolloMailTransport
from ..integrations.apollo_sequence_stop import ApolloStopError, _email, _id
from .apollo_draft_reviews import ApolloDraftReviews
from .apollo_recipient_policy import ApolloRecipientPolicy, digest
from .attio_reply_history import NoteLedger
from .attio_sync_intents import AttioSyncIntents


def _payload(target):
    return dict(contact_id=target['contact_id'], subject=target['subject'], body_html=target['body_html'],
        recipients=[dict(email=target['recipient'], contact_id=target['contact_id'], recipient_type_cd='to')],
        enable_tracking=False, attachment_ids=[])


class FixedHostOutreachTransport:
    """Allowlisted draft GET/POST only, using the existing fixed-host HTTP code."""
    def __init__(self, key, *, expected_team_id, expected, allow_create=False):
        if type(allow_create) is not bool:
            raise ApolloStopError('invalid_configuration')
        self._mail = ApolloMailTransport(key, expected_team_id=expected_team_id, expected=expected)
        self.expected = expected
        self.allow_create = allow_create

    def request_json(self, method, path, body=None):
        if not self.allow_create:
            raise ApolloStopError('requests_disabled')
        if method == 'GET' and path in ('/api/v1/users/api_profile',
                '/api/v1/contacts/' + self.expected.contact_id) and body is None:
            return self._mail._request(method, path)
        expected_payload = _payload(dict(contact_id=self.expected.contact_id, subject=self.expected.subject,
            body_html=self.expected.body_html, recipient=self.expected.recipient))
        if method == 'POST' and path == '/api/v1/emailer_messages' and body == expected_payload:
            return self._mail._request(method, path, body)
        raise ApolloStopError('request_not_allowed')


class ApolloOutreachIntake:
    CLAIM = 'apollo_outreach_intake_claimed'
    OUTCOME = 'apollo_outreach_intake_outcome'
    MAX_CLAIMS = NoteLedger.MAX_CLAIMS

    def __init__(self, policy, *, team_id, user_id, email_account_id, sender, transport_factory):
        if not isinstance(policy, ApolloRecipientPolicy) or not callable(transport_factory):
            raise InvalidInput('Recipient policy and lazy transport factory required')
        self.policy, self.tasks = policy, policy.tasks
        self.team_id, self.user_id, self.email_account_id = map(_id, (team_id, user_id, email_account_id))
        self.sender = _email(sender)
        self.transport_factory = transport_factory
        self.reviews = ApolloDraftReviews(self.tasks)

    def _local(self, conn, actor, args):
        self.tasks._owner(actor)
        company, person = self.policy._controls(conn, args['person_sync_key'])
        company_identity, identity = self.policy._identities(conn, person['company_sync_key'], args['person_sync_key'])
        if (str(company['company_record_id']) != company_identity['receipt']['record_id']
                or str(person['person_record_id']) != identity['receipt']['record_id']
                or person['recipient'] != _email(identity['natural_key'])
                or identity['source_task_id'] != task_uuid(args['source_task_id'])):
            raise Forbidden('Verified source recipient required')
        self.tasks.using(conn).get(args['source_task_id'])
        if company['suppressed'] or person['suppressed']:
            raise Forbidden('Recipient suppressed')
        if person['state'] in ('stopped', 'human_owned'):
            raise Forbidden('Recipient stopped or human owned')
        return dict(args, workspace_id=self.policy.workspace_id, company_sync_key=person['company_sync_key'],
            company_record_id=company_identity['receipt']['record_id'], person_record_id=identity['receipt']['record_id'],
            company_target_sha256=company_identity['target_sha256'], person_target_sha256=identity['target_sha256'],
            recipient=_email(identity['natural_key']), team_id=self.team_id, user_id=self.user_id,
            email_account_id=self.email_account_id, sender=self.sender)

    def _lock(self, conn, key):
        conn.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,0))',
            ('apollo-outreach:' + self.policy.workspace_id + ':' + key,))

    def _context(self, conn, target):
        rows = conn.execute("""SELECT * FROM audit_events WHERE kind=%s
            AND details->>'request_key'=%s AND details->>'workspace_id'=%s ORDER BY id LIMIT %s""",
            (self.CLAIM, target['request_key'], self.policy.workspace_id, self.MAX_CLAIMS + 1)).fetchall()
        if len(rows) > self.MAX_CLAIMS:
            raise Conflict('Intake claim limit exceeded')
        result = dict(status='not_recorded', review_id=None, digest=None, retry_allowed=False, send_authorized=False)
        for index, row in enumerate(rows):
            if row['details'].get('target') != target or row['details'].get('target_sha256') != digest(target):
                raise Conflict('Intake request target differs')
            outcomes = conn.execute("""SELECT details FROM audit_events WHERE kind=%s
                AND details->>'claim_id'=%s ORDER BY id LIMIT 2""", (self.OUTCOME, str(row['id']))).fetchall()
            if len(outcomes) > 1:
                raise Conflict('Intake outcomes conflict')
            result = dict(status='attempting', review_id=None, digest=None, retry_allowed=False, send_authorized=False)
            if outcomes:
                data = outcomes[0]['details']
                if data.get('target_sha256') != digest(target) or data.get('status') not in ('prepared', 'uncertain', 'not_dispatched'):
                    raise Conflict('Intake outcome integrity mismatch')
                result['status'] = data['status']
                if data['status'] == 'prepared':
                    review_id = task_uuid(data.get('review_id'))
                    fingerprint = data.get('digest')
                    review = conn.execute('SELECT * FROM apollo_draft_reviews WHERE id=%s', (review_id,)).fetchone()
                    binding = conn.execute('SELECT * FROM apollo_review_recipients WHERE review_id=%s', (review_id,)).fetchone()
                    if (type(fingerprint) is not str or not re.fullmatch('[0-9a-f]{64}', fingerprint)
                            or not review or not binding or review['digest'] != fingerprint
                            or digest(review['snapshot']) != fingerprint or binding['review_digest'] != fingerprint
                            or binding['person_sync_key'] != target['person_sync_key']
                            or str(review['source_task_id']) != target['source_task_id']):
                        raise Conflict('Intake review receipt mismatch')
                    result.update(review_id=str(review_id), digest=fingerprint)
                elif data.get('review_id') is not None or data.get('digest') is not None:
                    raise Conflict('Unfinished intake cannot claim a review receipt')
            if index < len(rows) - 1 and result['status'] != 'not_dispatched':
                raise Conflict('Intake claim sequence mismatch')
        result['retry_allowed'] = result['status'] == 'not_dispatched' and len(rows) < self.MAX_CLAIMS
        return result

    def _claim(self, actor, args, target, retry):
        with connect(self.tasks.database_url) as conn:
            self._lock(conn, target['request_key'])
            if self._local(conn, actor, args) != target:
                raise Conflict('Intake recipient changed')
            current = self._context(conn, target)
            if current['status'] != 'not_recorded' and not (retry and current['retry_allowed']):
                return None, current
            self.tasks.using(conn)._event(conn, actor, self.CLAIM, None, 'attempting',
                'Owner requested one exact provider draft; no sending authority', details=dict(
                    request_key=target['request_key'], workspace_id=self.policy.workspace_id,
                    target=target, target_sha256=digest(target)))
            row = conn.execute("""SELECT id FROM audit_events WHERE kind=%s
                AND details->>'request_key'=%s AND details->>'workspace_id'=%s ORDER BY id DESC LIMIT 1""",
                (self.CLAIM, target['request_key'], self.policy.workspace_id)).fetchone()
            return str(row['id']), None

    def _finish(self, actor, target, claim_id, status, review=None):
        with connect(self.tasks.database_url) as conn:
            self.tasks.using(conn)._event(conn, actor, self.OUTCOME, 'attempting', status,
                'Provider draft intake outcome; no decision release or send', details=dict(
                    claim_id=claim_id, target_sha256=digest(target), status=status,
                    review_id=review['review_id'] if review else None, digest=review['digest'] if review else None))
            return self._context(conn, target)

    def prepare(self, actor, *, request_key, source_task_id, person_sync_key, contact_id,
                subject, body_html, reason, retry=False):
        self.tasks._owner(actor)
        if type(retry) is not bool:
            raise InvalidInput('Retry must be explicit boolean')
        args = dict(request_key=AttioSyncIntents._key(request_key), source_task_id=str(task_uuid(source_task_id)),
            person_sync_key=self.policy._key(person_sync_key), contact_id=_id(contact_id),
            subject=subject, body_html=body_html, reason=self.policy._reason(reason))
        # Validate complete local input before the factory can load credentials.
        DraftExpectation(self.user_id, self.email_account_id, args['contact_id'], self.sender,
                         self.sender, subject, body_html)
        with connect(self.tasks.database_url) as conn:
            self._lock(conn, args['request_key'])
            target = self._local(conn, actor, args)
            current = self._context(conn, target)
            if current['status'] != 'not_recorded' and not (retry and current['retry_allowed']):
                return current
        try:
            transport = self.transport_factory(deepcopy(target))
            profile = transport.request_json('GET', '/api/v1/users/api_profile')
            if (type(profile) is not dict or profile.get('team_id') != self.team_id
                    or profile.get('id') != self.user_id or _email(profile.get('email')) != self.sender):
                raise ValueError()
            response = transport.request_json('GET', '/api/v1/contacts/' + args['contact_id'])
            contact = response.get('contact') if type(response) is dict else None
            if (type(contact) is not dict or contact.get('id') != args['contact_id']
                    or _email(contact.get('email')) != target['recipient']):
                raise ValueError()
        except Exception:
            claim_id, current = self._claim(actor, args, target, retry)
            return current if claim_id is None else self._finish(actor, target, claim_id, 'not_dispatched')
        claim_id, current = self._claim(actor, args, target, retry)
        if claim_id is None:
            return current
        try:
            # From this call onward every failure is uncertain, including a
            # claimed non-dispatch exception from an arbitrary injected callable.
            response = transport.request_json('POST', '/api/v1/emailer_messages', _payload(target))
            draft = response.get('emailer_message') if type(response) is dict else None
            if type(draft) is not dict:
                raise ValueError()
            # Live Apollo reports secondary tracking as null when off. Anything
            # but null/false stays unverified, and enable_tracking must be false.
            click, opened = draft.get('click_tracking_enabled'), draft.get('open_tracking_enabled')
            if click not in (None, False) or opened not in (None, False):
                raise ValueError()
            expected = DraftExpectation(self.user_id, self.email_account_id, args['contact_id'],
                self.sender, target['recipient'], subject, draft.get('body_html'), False, click, opened)
            checked = check_draft(response, expected=expected)
            if checked['status'] != 'snapshot_matches':
                raise ValueError()
            # Revalidate local identity after HTTP as well; partial reviews never
            # authorize sending and are not retried on a lost binding/outcome.
            with connect(self.tasks.database_url) as conn:
                if self._local(conn, actor, args) != target:
                    raise Conflict('Intake recipient changed')
            review = self.reviews.prepare(actor, source_task_id=args['source_task_id'],
                expected=expected, provider_draft=response)
            self.policy.bind_review(actor, review['review_id'], person_sync_key=args['person_sync_key'],
                expected_digest=review['digest'], reason=reason)
        except Exception:
            return self._finish(actor, target, claim_id, 'uncertain')
        return self._finish(actor, target, claim_id, 'prepared', review)
