"""Owner-run composition of existing CRM sync intents and recipient controls.

No credentials, Apollo discovery, qualification, activation, draft or send.
Unresolved sync stops the composition; reconciliation is a separate explicit read.
"""
from copy import deepcopy

from ..core import Conflict, Forbidden, InvalidInput, task_uuid
from ..db import connect
from ..integrations.attio_records import _domain, _email, _text, AttioRecordError
from .apollo_recipient_policy import ApolloRecipientPolicy, digest
from .attio_sync_intents import AttioSyncIntents


class ApolloRecipientOnboarding:
    KIND = 'apollo_recipient_onboarding_prepared'

    def __init__(self, policy, *, client, enabled=False):
        if not isinstance(policy, ApolloRecipientPolicy) or type(enabled) is not bool:
            raise InvalidInput('Recipient policy and explicit boolean required')
        self.policy, self.tasks = policy, policy.tasks
        self.sync = AttioSyncIntents(self.tasks, client=client, enabled=enabled)

    def _target(self, actor, source_task_id, company, person, reason):
        self.tasks._owner(actor)
        if not self.sync.enabled:
            raise Forbidden('Recipient onboarding is disabled')
        source = str(task_uuid(source_task_id))
        reason = self.policy._reason(reason)
        if type(company) is not dict or set(company) != {'domain', 'name'}:
            raise InvalidInput('Company requires domain and name')
        if type(person) is not dict or set(person) != {'email', 'first_name', 'last_name', 'full_name'}:
            raise InvalidInput('Person requires email first_name last_name full_name')
        try:
            company = dict(domain=_domain(company['domain']), name=_text(company['name']))
            person = dict(email=_email(person['email']), **{k: _text(person[k])
                          for k in ('first_name', 'last_name', 'full_name')})
        except AttioRecordError:
            raise InvalidInput('Invalid onboarding identity fields') from None
        for slug in ('companies', 'people'):
            _, workspace_id, _ = self.sync._validate_client_metadata(slug)
            if workspace_id != self.policy.workspace_id:
                raise Forbidden('Onboarding workspace mismatch')
        return dict(source_task_id=source, workspace_id=self.policy.workspace_id,
                    company=company, person=person, reason=reason)

    def _keys(self, target):
        # One company can hold many people, so each key follows its own natural
        # identity. Changed data for the same address conflicts in _remember.
        workspace = target['workspace_id']
        return ('recipient-company:' + digest(dict(workspace_id=workspace, domain=target['company']['domain'])),
                'recipient-person:' + digest(dict(workspace_id=workspace, email=target['person']['email'])))

    def _company_sync(self, actor, target, company_key):
        """A company already bound by an earlier person is reused, never rewritten."""
        with connect(self.tasks.database_url) as conn:
            row = conn.execute('SELECT target FROM attio_sync_intents WHERE request_key=%s', (company_key,)).fetchone()
        if not row:
            return self.sync.prepare(actor, request_key=company_key, source_task_id=target['source_task_id'],
                                     object_slug='companies', fields=target['company'])
        if row['target']['fields'] != target['company']:
            raise Conflict('Onboarding company data changed')
        return self.sync.get(actor, company_key)

    def _guard(self, conn, target, company_key, person_key):
        self.tasks.using(conn).get(target['source_task_id'])
        workspace, email = target['workspace_id'], target['person']['email']
        # Block opt-outs and competing local identities before provider I/O.
        suppressed = conn.execute("""SELECT 1 FROM apollo_recipient_controls p
            JOIN apollo_company_controls c ON c.company_sync_key=p.company_sync_key
            WHERE p.workspace_id=%s AND p.recipient=%s AND (p.suppressed OR c.suppressed)
            UNION ALL SELECT 1 FROM apollo_company_controls c JOIN attio_sync_intents i
            ON i.request_key=c.company_sync_key WHERE c.workspace_id=%s AND c.suppressed
            AND i.object_slug='companies' AND i.natural_key=%s LIMIT 1""",
            (workspace, email, workspace, target['company']['domain'])).fetchone()
        if suppressed:
            raise Forbidden('Recipient suppressed')
        collision = conn.execute("""SELECT 1 FROM attio_sync_intents WHERE workspace_id=%s
            AND ((object_slug='companies' AND natural_key=%s AND request_key<>%s)
              OR (object_slug='people' AND natural_key=%s AND request_key<>%s)) LIMIT 1""",
            (workspace, target['company']['domain'], company_key, email, person_key)).fetchone()
        if collision:
            raise Conflict('CRM identity already bound by another request')

    def _remember(self, actor, target, company_key, person_key):
        with connect(self.tasks.database_url) as conn:
            conn.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,0))',
                         ('recipient-onboarding:' + person_key,))
            self._guard(conn, target, company_key, person_key)
            rows = conn.execute("""SELECT details FROM audit_events WHERE kind=%s
                AND details->>'person_sync_key'=%s ORDER BY id LIMIT 2""", (self.KIND, person_key)).fetchall()
            if len(rows) > 1:
                raise Conflict('Onboarding target ambiguous')
            if rows:
                if rows[0]['details'].get('target') != target or rows[0]['details'].get('target_sha256') != digest(target):
                    raise Conflict('Onboarding data changed')
                return
            self.tasks.using(conn)._event(conn, actor, self.KIND, None, 'prepared',
                'Owner requested CRM create-or-link and paused controls only', details=dict(
                    target=target, target_sha256=digest(target), company_sync_key=company_key, person_sync_key=person_key))

    def onboard(self, actor, *, source_task_id, company, person, reason):
        target = self._target(actor, source_task_id, deepcopy(company), deepcopy(person), reason)
        company_key, person_key = self._keys(target)
        self._remember(actor, target, company_key, person_key)
        result = dict(company_sync_key=company_key, person_sync_key=person_key,
                      state=None, send_authorized=False)
        company_sync = self._company_sync(actor, target, company_key)
        if company_sync['status'] == 'prepared':
            company_sync = self.sync.run_once(actor, company_key)
        if company_sync['status'] != 'linked':
            return dict(result, stage='company', status=company_sync['status'])
        # Validate the person input against the immutable verified company receipt.
        fields = dict(target['person'], company_record_id=company_sync['receipt']['record_id'])
        person_sync = self.sync.prepare(actor, request_key=person_key, source_task_id=target['source_task_id'],
                                        object_slug='people', fields=fields)
        if person_sync['status'] == 'prepared':
            person_sync = self.sync.run_once(actor, person_key)
        if person_sync['status'] != 'linked':
            return dict(result, stage='person', status=person_sync['status'])
        with connect(self.tasks.database_url) as conn:
            self._guard(conn, target, company_key, person_key)
        controls = self.policy.prepare(actor, company_sync_key=company_key, person_sync_key=person_key, reason=reason)
        # Existing conversation state is preserved by policy.prepare; never reset
        # an owner's later activation, stop or takeover on an onboarding replay.
        return dict(result, stage='controls', status='prepared', state=controls['state'])

    def reconcile_read_only(self, actor, request_key):
        self.tasks._owner(actor)
        return self.sync.reconcile_read_only(actor, request_key)
