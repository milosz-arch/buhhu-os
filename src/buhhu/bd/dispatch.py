"""Durable asynchronous dispatch boundary, exercised ONLY with synthetic mail.

Uses existing BD messages, exact approvals, outbox and Core exception tasks.
The claim commits before the simulator runs; any ambiguous outcome needs
reconciliation, never a new submit. No Apollo client or live dispatch grant is
introduced here. Legacy simulate_send grants cannot authorize real email.
"""

from datetime import timedelta
import re
from uuid import uuid4

from psycopg.types.json import Jsonb

from ..core import Conflict, Forbidden, InvalidInput, NotFound
from ..db import connect
from .service import BDService, digest, synthetic_reference, wire


MODE = 'async_rehearsal'
LEASE_SECONDS = 60


class SyntheticAsyncMailbox:
    """Pure acceptance fixture. Queue acceptance does not mean delivery."""

    def simulate_submit(self, payload, *, transport_key):
        return {
            'synthetic': True, 'delivered': False, 'status': 'simulated_accepted',
            'transport_key': transport_key, 'digest': digest(payload),
            'sender': payload['sender'], 'recipient': payload['recipient'],
            'provider_message_id': 'mock-message:' + digest(payload),
        }


class DispatchRehearsal:
    """Trusted local-owner service, not a live worker or network API.

    Injected simulators are trusted test code, not plugins supplied by inbound
    email. Only cold/reply/followup fixtures are supported; ToB stays on the
    existing path until its attachment/commercial completion is implemented.
    """

    def __init__(self, bd: BDService, *, simulator=None):
        self.bd = bd
        self.database_url = bd.database_url
        self.simulator = simulator if simulator is not None else SyntheticAsyncMailbox()

    def _load(self, conn, message_id, version):
        self.bd.tasks._version(version)
        company, message, _ = self.bd._message(conn, message_id)
        submitted = conn.execute('SELECT * FROM bd_message_versions WHERE message_id=%s AND version=%s',
                                 (message['id'], version)).fetchone()
        row = conn.execute('SELECT * FROM bd_outbox WHERE message_id=%s AND version=%s FOR UPDATE',
                           (message['id'], version)).fetchone()
        if not row:
            raise NotFound('Dispatch intent not found')
        if row['dispatch_mode'] != MODE:
            raise Conflict('Message belongs to the legacy simulator')
        return company, message, submitted, row

    @staticmethod
    def _summary(row):
        # Payload remains in the existing immutable version and outbox snapshot.
        return wire({key: row[key] for key in (
            'message_id', 'version', 'dispatch_mode', 'status', 'attempts',
            'transport_key', 'digest', 'receipt', 'error_code', 'stop_requested',
            'claimed_at', 'lease_until', 'reconciliation_source')})

    def get(self, actor, message_id, *, version):
        self.bd._owner(actor)
        with connect(self.database_url) as conn:
            return self._summary(self._load(conn, message_id, version)[3])

    def prepare(self, actor, message_id, *, version):
        self.bd._owner(actor)
        with connect(self.database_url) as conn:
            company, message, submitted = self.bd._message(conn, message_id, version=version)
            if message['kind'] == 'terms':
                raise Forbidden('Terms dispatch is not supported by this rehearsal')
            existing = conn.execute('SELECT * FROM bd_outbox WHERE message_id=%s AND version=%s',
                                    (message['id'], version)).fetchone()
            if existing:
                if existing['dispatch_mode'] != MODE:
                    raise Conflict('Message belongs to the legacy simulator')
                return self._summary(existing)
            self.bd._send_checks(conn, company, message, submitted)
            key = f"{message['id']}:{version}:{submitted['digest']}"
            row = conn.execute('''INSERT INTO bd_outbox
                (message_id,version,transport_key,payload,digest,status,dispatch_mode)
                VALUES (%s,%s,%s,%s,%s,'prepared',%s) RETURNING *''',
                               (message['id'], version, key, Jsonb(submitted['payload']),
                                submitted['digest'], MODE)).fetchone()
            self.bd._audit(conn, company['id'], actor, 'dispatch_prepared', None, 'prepared',
                           'Exact approved synthetic action durably staged; nothing submitted',
                           message_id=message['id'], version=version, digest=submitted['digest'])
            return self._summary(row)

    def _transition(self, conn, company, message, row, actor, status, reason, **updates):
        # Fixed columns only; never compose SQL from supplied provider fields.
        receipt = updates.get('receipt', row['receipt'])
        source = updates.get('source', row['reconciliation_source'])
        error = updates.get('error', None)
        changed = conn.execute('''UPDATE bd_outbox SET status=%s,receipt=%s,error_code=%s,
            reconciliation_source=%s,updated_at=clock_timestamp()
            WHERE message_id=%s AND version=%s RETURNING *''',
                               (status, Jsonb(receipt) if receipt is not None else None, error, source,
                                row['message_id'], row['version'])).fetchone()
        self.bd._audit(conn, company['id'], actor, 'dispatch_state', row['status'], status, reason,
                       message_id=message['id'], version=row['version'], attempt_token=row['attempt_token'],
                       stop_requested=row['stop_requested'], source=source,
                       receipt=receipt, previous_receipt=row['receipt'])
        return changed

    def _attention(self, conn, company, row, actor, reason):
        return self.bd._dispatch_attention(conn, company['id'], row['message_id'], row['version'], actor, reason)

    def _resolve_attention(self, conn, row, actor, reason):
        prefix = f"dispatch:{row['message_id']}:{row['version']}"
        actions = conn.execute('''SELECT action_key FROM bd_actions WHERE
            action_key=%s OR action_key LIKE %s''', (prefix, prefix + ':%')).fetchall()
        for action in actions:
            self.bd._resolve(conn, actor, action['action_key'], reason)

    @staticmethod
    def _receipt(value, row, allowed):
        if not isinstance(value, dict):
            raise InvalidInput('invalid_dispatch_receipt')
        fields = {'synthetic', 'delivered', 'status', 'transport_key', 'digest',
                  'sender', 'recipient', 'provider_message_id'}
        payload = row['payload']
        if (set(value) != fields or value['synthetic'] is not True or value['delivered'] is not False
                or not isinstance(value['status'], str) or value['status'] not in allowed
                or value['transport_key'] != row['transport_key'] or value['digest'] != row['digest']
                or value['sender'] != payload['sender'] or value['recipient'] != payload['recipient']
                or not isinstance(value['provider_message_id'], str)
                or not re.fullmatch(r'mock-message:[a-zA-Z0-9_-]{1,100}', value['provider_message_id'])):
            raise InvalidInput('invalid_dispatch_receipt')
        previous = row['receipt']
        if previous and previous['provider_message_id'] != value['provider_message_id']:
            raise Conflict('Provider message identity changed')
        return wire(value)

    def dispatch(self, actor, message_id, *, version):
        self.bd._owner(actor)
        with connect(self.database_url) as conn:
            company, message, submitted, row = self._load(conn, message_id, version)
            if row['status'] != 'prepared':
                return self._summary(row)  # no retry, including timeout/crash/accepted
            if message['version'] != version:
                raise Conflict('Stale message version')
            try:
                self.bd._send_checks(conn, company, message, submitted)
                if (row['stop_requested'] or row['payload'] != submitted['payload']
                        or row['digest'] != submitted['digest'] or digest(row['payload']) != row['digest']):
                    raise Forbidden('dispatch_snapshot_mismatch_or_stopped')
            except Forbidden as exc:
                row = self._transition(conn, company, message, row, actor, 'cancelled',
                                       'Dispatch cancelled before submission', error=str(exc))
                self._attention(conn, company, row, actor, str(exc))
                return self._summary(row)
            token = uuid4()
            row = conn.execute('''UPDATE bd_outbox SET status='dispatching',attempts=1,
                attempt_token=%s,claimed_at=clock_timestamp(),
                lease_until=clock_timestamp() + %s,updated_at=clock_timestamp()
                WHERE message_id=%s AND version=%s RETURNING *''',
                               (token, timedelta(seconds=LEASE_SECONDS), message['id'], version)).fetchone()
            self.bd._audit(conn, company['id'], actor, 'dispatch_claimed', 'prepared', 'dispatching',
                           'Durable single-attempt claim before simulator I/O',
                           message_id=message['id'], version=version, attempt_token=token)
        # No database transaction, row lock, credentials or live HTTP at this boundary.
        try:
            value = self.simulator.simulate_submit(wire(row['payload']), transport_key=row['transport_key'])
            receipt = self._receipt(value, row, {'simulated_accepted'})
        except Exception:
            # Includes timeouts and malformed acknowledgements: cannot prove no send.
            receipt = None
        with connect(self.database_url) as conn:
            company, message, _, current = self._load(conn, message_id, version)
            if current['attempt_token'] != token:
                raise Conflict('Dispatch attempt changed')
            if current['status'] not in ('dispatching', 'uncertain'):
                if receipt is not None and (current['status'] == 'confirmed_not_sent'
                        or (current['receipt'] and current['receipt']['provider_message_id'] != receipt['provider_message_id'])):
                    current = self._transition(conn, company, message, current, actor, 'uncertain',
                                               'Late acknowledgement conflicts with reconciled evidence',
                                               receipt=receipt, error='late_receipt_conflict')
                    self.bd._halt_dispatches(conn, company['id'], actor, 'late_receipt_conflict')
                    self._attention(conn, company, current, actor, 'late_receipt_conflict')
                    return self._summary(self._load(conn, message_id, version)[3])
                # A concurrent reconciler owns the durable outcome; no overwrites.
                return self._summary(current)
            if receipt is None:
                row = self._transition(conn, company, message, current, actor, 'uncertain',
                                       'Submission outcome unknown; automatic resubmission prohibited',
                                       error='submission_outcome_unknown')
                self._attention(conn, company, row, actor, 'submission_outcome_unknown')
            else:
                row = self._transition(conn, company, message, current, actor, 'simulated_accepted',
                                       'Synthetic queue acceptance; delivery remains unconfirmed', receipt=receipt)
                if current['stop_requested']:
                    self._attention(conn, company, row, actor, 'stop_raced_with_submission')
                else:
                    self._resolve_attention(conn, row, actor,
                                            'Synthetic receipt found; reconciliation still required')
            return self._summary(row)

    def recover(self, actor, message_id, *, version):
        """Expired claims become uncertain, never prepared. Late receipts may reconcile."""
        self.bd._owner(actor)
        with connect(self.database_url) as conn:
            company, message, _, row = self._load(conn, message_id, version)
            expired = conn.execute('SELECT clock_timestamp() >= %s AS expired',
                                   (row['lease_until'],)).fetchone()['expired']
            if row['status'] == 'dispatching' and expired:
                row = self._transition(conn, company, message, row, actor, 'uncertain',
                                       'Worker claim expired; do not submit again', error='worker_outcome_unknown')
                self._attention(conn, company, row, actor, 'worker_outcome_unknown')
            return self._summary(row)

    def reconcile(self, actor, message_id, *, version, receipt, source):
        """Record an explicit synthetic observation. Never auto-retry a negative result."""
        self.bd._owner(actor)
        source = synthetic_reference(source)
        with connect(self.database_url) as conn:
            company, message, submitted, row = self._load(conn, message_id, version)
            value = self._receipt(receipt, row, {'simulated_accepted', 'simulated_sent', 'confirmed_not_sent'})
            if row['status'] in ('simulated_sent', 'confirmed_not_sent'):
                if row['receipt'] == value and row['reconciliation_source'] == source:
                    return self._summary(row)
                raise Conflict('Terminal dispatch observation conflicts with existing evidence')
            if row['status'] not in ('uncertain', 'simulated_accepted'):
                raise Conflict('Only an uncertain or accepted attempt can be reconciled')
            if row['status'] == 'simulated_accepted' and value['status'] == 'confirmed_not_sent':
                raise Conflict('Acceptance cannot be disproved by an unsupported negative observation')
            if row['status'] == value['status'] and row['receipt'] == value and row['reconciliation_source'] == source:
                return self._summary(row)
            row = self._transition(conn, company, message, row, actor, value['status'],
                                   'Explicit synthetic provider observation recorded', receipt=value, source=source)
            if value['status'] == 'simulated_sent':
                if message['version'] != version:
                    raise Conflict('Cannot apply an old-version observation to the current message')
                conn.execute("UPDATE bd_messages SET status='simulated_sent' WHERE id=%s", (message['id'],))
                core = self.bd.tasks.using(conn)
                task = core.get(submitted['task_id'])
                if task['status'] == 'review' and task['approval'] == 'approved':
                    core.transition(actor, task['id'], 'done', version=task['version'],
                                    reason='Synthetic dispatch reconciled; no real email transmitted')
                # Never rewind a reply, suppression, meeting or manual takeover.
                if (message['kind'] == 'cold' and not row['stop_requested'] and not company['suppressed']
                        and company['status'] in ('researched', 'prioritized')):
                    self.bd._state(conn, company, actor, 'contacted', 'Synthetic send reconciled')
            if value['status'] in ('simulated_sent', 'confirmed_not_sent') and not row['stop_requested']:
                self._resolve_attention(conn, row, actor, 'Outcome reconciled; no automatic retry or next message')
            return self._summary(row)
