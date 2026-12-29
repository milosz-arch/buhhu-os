"""Durable create-or-link Attio CRM synchronization intent, linked to Core tasks.

Stores execution metadata for company and person synchronization without overwriting
existing records or creating parallel CRM databases. All external I/O occurs outside
the database transaction.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any
from uuid import uuid4
from psycopg.types.json import Jsonb

from ..core import Conflict, Forbidden, InvalidInput, NotFound, task_uuid
from ..db import connect
from ..integrations.attio_records import (
    AttioRecordError,
    RecordReceipt,
    _domain,
    _email,
    _text,
    _uuid,
)


class AttioSyncIntents:
    def __init__(self, tasks, *, client=None, enabled: bool = False):
        if type(enabled) is not bool:
            raise InvalidInput('enabled must be boolean')
        self.tasks = tasks
        self.database_url = tasks.database_url
        self.client = client
        self.enabled = enabled

    @staticmethod
    def _key(key: str) -> str:
        if (type(key) is not str or not 1 <= len(key) <= 200 or not key.isascii()
                or any(ord(c) < 33 or ord(c) > 126 for c in key)):
            raise InvalidInput('Invalid request key')
        return key

    @staticmethod
    def _summary(row: dict) -> dict:
        receipt_data = row.get('receipt')
        return {
            'request_key': row['request_key'],
            'task_id': str(row['task_id']),
            'source_task_id': str(row['source_task_id']),
            'object_slug': row['object_slug'],
            'status': row['status'],
            'receipt': receipt_data,
            'reconciliation_source': row.get('reconciliation_source'),
            'record_id': receipt_data.get('record_id') if receipt_data else None,
            'retry_allowed': False,
        }

    @staticmethod
    def _validate_receipt(receipt: Any, expected_obj: str, expected_workspace_id: str, expected_object_id: str, *, created: bool) -> dict[str, Any]:
        """Strictly validates all receipt fields and UUIDs using _uuid."""
        if not isinstance(receipt, RecordReceipt):
            raise InvalidInput('invalid_receipt_type')
        if receipt.object_slug != expected_obj:
            raise Conflict('receipt_object_slug_mismatch')
        if type(receipt.created) is not bool or receipt.created is not created:
            raise Conflict('receipt_created_flag_mismatch')

        try:
            val_workspace = _uuid(receipt.workspace_id)
            val_object = _uuid(receipt.object_id)
            val_record = _uuid(receipt.record_id)
        except AttioRecordError:
            raise Conflict('invalid_receipt_uuid') from None

        if val_workspace != expected_workspace_id or val_object != expected_object_id:
            raise Conflict('receipt_account_or_object_mismatch')

        return {
            'object_slug': receipt.object_slug,
            'workspace_id': val_workspace,
            'object_id': val_object,
            'record_id': val_record,
            'created': receipt.created,
        }

    def _validate_client_metadata(self, object_slug: str) -> tuple[str, str, str]:
        """Validates client workspace metadata before DB access using client contracts."""
        if self.client is None:
            raise InvalidInput('Client binding is required')

        raw_slug = getattr(self.client, 'workspace_slug', None)
        raw_ws_id = getattr(self.client, 'workspace_id', None)
        raw_obj_ids = getattr(self.client, 'object_ids', None)

        try:
            ws_slug = _text(raw_slug, 200)
            ws_id = _uuid(raw_ws_id)
            if type(raw_obj_ids) is not dict or set(raw_obj_ids) != {'companies', 'people'}:
                raise InvalidInput('invalid_client_metadata')
            obj_id = _uuid(raw_obj_ids.get(object_slug))
        except AttioRecordError:
            raise InvalidInput('invalid_client_metadata') from None

        return ws_slug, ws_id, obj_id

    def prepare(self, actor, *, request_key: str, source_task_id, object_slug: str, fields: dict) -> dict:
        self.tasks._owner(actor)
        self._key(request_key)
        source_task_id = task_uuid(source_task_id)

        if type(object_slug) is not str or object_slug not in ('companies', 'people'):
            raise InvalidInput('object_slug must be either companies or people')

        if type(fields) is not dict:
            raise InvalidInput('fields must be a dictionary')

        # Defect 2: Validate client workspace metadata before any DB access
        ws_slug, ws_id, obj_id = self._validate_client_metadata(object_slug)

        # Canonicalize and validate fields per object slug using existing helpers
        try:
            if object_slug == 'companies':
                expected_keys = {'domain', 'name'}
                if set(fields.keys()) != expected_keys:
                    raise InvalidInput('companies fields must contain exactly domain and name')
                canonical_domain = _domain(fields['domain'])
                canonical_name = _text(fields['name'])
                natural_key = canonical_domain
                canonical_fields = {'domain': canonical_domain, 'name': canonical_name}
            else:
                expected_keys = {'email', 'first_name', 'last_name', 'full_name', 'company_record_id'}
                if set(fields.keys()) != expected_keys:
                    raise InvalidInput('people fields must contain email, first_name, last_name, full_name, company_record_id')
                canonical_email = _email(fields['email'])
                canonical_first = _text(fields['first_name'])
                canonical_last = _text(fields['last_name'])
                canonical_full = _text(fields['full_name'])
                canonical_company_record_id = _uuid(fields['company_record_id'])
                natural_key = canonical_email
                canonical_fields = {
                    'email': canonical_email,
                    'first_name': canonical_first,
                    'last_name': canonical_last,
                    'full_name': canonical_full,
                    'company_record_id': canonical_company_record_id,
                }
        except AttioRecordError as exc:
            raise InvalidInput(f'Invalid field data: {exc.code}') from None

        # Target payload stores exact account binding without credentials
        target = {
            'source_task_id': str(source_task_id),
            'object_slug': object_slug,
            'natural_key': natural_key,
            'fields': canonical_fields,
            'workspace_slug': ws_slug,
            'workspace_id': ws_id,
            'object_id': obj_id,
        }
        fingerprint = hashlib.sha256(json.dumps(target, sort_keys=True, separators=(',', ':')).encode()).hexdigest()

        with connect(self.database_url) as conn:
            # Defect 3: Consistent lock order to avoid deadlocks:
            # 1. Lock request_key
            conn.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))', (f'attio-sync-key:{request_key}',))
            # 2. Lock scoped natural identity
            lock_name = f'attio-sync-identity:{ws_id}:{obj_id}:{natural_key}'
            conn.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))', (lock_name,))

            # Check if this request_key already exists (replay check)
            existing_row = conn.execute('SELECT * FROM attio_sync_intents WHERE request_key=%s', (request_key,)).fetchone()
            if existing_row:
                if existing_row['target_sha256'] != fingerprint:
                    raise Conflict('Request key already binds another target')
                return self._summary(existing_row)

            # Check if another request_key already binds this scoped natural identity
            nat_row = conn.execute(
                'SELECT * FROM attio_sync_intents WHERE workspace_id=%s AND object_id=%s AND natural_key=%s',
                (ws_id, obj_id, natural_key)
            ).fetchone()
            if nat_row:
                raise Conflict('Natural identity already bound by another request key')

            core = self.tasks.using(conn)
            core.get(source_task_id)

            # Defect 7: Safe generic bounded task title to prevent exceeding display bounds
            task_title = f"Sync Attio {object_slug[:-1]}"
            task = core.create(
                actor,
                title=task_title,
                description=f"Attio {object_slug} create-or-link metadata; source task {source_task_id}. Execution only; not an approval.",
                approval_required=False,
            )

            row = conn.execute(
                """INSERT INTO attio_sync_intents
                (request_key, task_id, source_task_id, workspace_id, object_id, object_slug, natural_key, target, target_sha256, status)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'prepared') RETURNING *""",
                (request_key, task['id'], source_task_id, ws_id, obj_id, object_slug, natural_key, Jsonb(target), fingerprint)
            ).fetchone()

            core._event(
                conn,
                actor,
                'attio_sync_prepared',
                None,
                'prepared',
                'Attio sync intent and Core task stored atomically',
                task=task,
                details={'request_key': request_key, 'target_sha256': fingerprint, 'object_slug': object_slug}
            )
            return self._summary(row)

    def get(self, actor, request_key: str) -> dict:
        self.tasks._owner(actor)
        self._key(request_key)
        with connect(self.database_url) as conn:
            row = conn.execute('SELECT * FROM attio_sync_intents WHERE request_key=%s', (request_key,)).fetchone()
            if not row:
                raise NotFound('Attio sync intent not found')
            return self._summary(row)

    def run_once(self, actor, request_key: str) -> dict:
        self.tasks._owner(actor)
        self._key(request_key)
        if not self.enabled or self.client is None or self.client.allow_writes is not True:
            raise Forbidden('Attio sync execution or writing is disabled')

        with connect(self.database_url) as conn:
            row = conn.execute('SELECT * FROM attio_sync_intents WHERE request_key=%s FOR UPDATE', (request_key,)).fetchone()
            if not row:
                raise NotFound('Attio sync intent not found')
            if row['status'] != 'prepared':
                return self._summary(row)

            core = self.tasks.using(conn)
            task = core._task(conn, row['task_id'], lock=True)
            if task['status'] in ('cancelled', 'done'):
                raise Conflict('Terminal Core task cannot start a CRM sync attempt')

            target = row['target']
            ws_slug, ws_id, obj_id = self._validate_client_metadata(target['object_slug'])
            if (ws_slug != target['workspace_slug'] or
                    ws_id != target['workspace_id'] or
                    obj_id != target['object_id']):
                raise Forbidden('Client account binding differs from prepared target')

            token = uuid4()
            conn.execute(
                "UPDATE attio_sync_intents SET status='attempting', attempt_token=%s, updated_at=clock_timestamp() WHERE request_key=%s",
                (token, request_key)
            )
            core._event(
                conn,
                actor,
                'attio_sync_claimed',
                'prepared',
                'attempting',
                'Single sync attempt claimed before provider I/O',
                details={'request_key': request_key, 'attempt_token': str(token)}
            )

        obj_slug = target['object_slug']
        fields = target['fields']
        receipt_json = None
        newly_linked = False

        try:
            # Step 1: Query exact existing record
            if obj_slug == 'companies':
                existing_receipt = self.client.find_company(fields['domain'])
            else:
                existing_receipt = self.client.find_person(fields['email'])

            if existing_receipt is not None:
                # Defect 1: Strict validation of query receipt with _uuid; created must be False
                receipt_json = self._validate_receipt(
                    existing_receipt, obj_slug, target['workspace_id'], target['object_id'], created=False
                )
                newly_linked = True
            else:
                # Step 2: Only if no match, call corresponding create
                if obj_slug == 'companies':
                    create_receipt = self.client.create_company(domain=fields['domain'], name=fields['name'])
                else:
                    create_receipt = self.client.create_person(
                        email=fields['email'],
                        first_name=fields['first_name'],
                        last_name=fields['last_name'],
                        full_name=fields['full_name'],
                        company_record_id=fields['company_record_id'],
                    )

                # Defect 1: Strict validation of create receipt with _uuid; created must be True
                receipt_json = self._validate_receipt(
                    create_receipt, obj_slug, target['workspace_id'], target['object_id'], created=True
                )
                newly_linked = True
        except Exception:
            receipt_json = None
            newly_linked = False

        status = 'linked' if newly_linked else 'uncertain'

        with connect(self.database_url) as conn:
            row = conn.execute('SELECT * FROM attio_sync_intents WHERE request_key=%s FOR UPDATE', (request_key,)).fetchone()
            if row['attempt_token'] != token or row['status'] not in ('attempting', 'uncertain'):
                raise Conflict('Sync attempt ownership changed')

            row = conn.execute(
                """UPDATE attio_sync_intents SET status=%s, receipt=%s, updated_at=clock_timestamp()
                WHERE request_key=%s RETURNING *""",
                (status, Jsonb(receipt_json) if receipt_json else None, request_key)
            ).fetchone()

            core = self.tasks.using(conn)
            task = core._task(conn, row['task_id'], lock=True)
            if task['status'] not in ('cancelled', 'done'):
                if status == 'linked':
                    core._change(
                        conn,
                        task,
                        actor,
                        'attio_sync_completed',
                        'CRM entity verified and linked',
                        status='done',
                        result=Jsonb(self._summary(row))
                    )
                else:
                    core._change(
                        conn,
                        task,
                        actor,
                        'attio_sync_outcome',
                        'Sync outcome uncertain; requires separate read-only reconciliation',
                        status='waiting',
                        result=Jsonb(self._summary(row))
                    )
            else:
                core._event(
                    conn,
                    actor,
                    'attio_sync_late_outcome',
                    task['status'],
                    task['status'],
                    'Late sync outcome recorded without reopening terminal task',
                    task=task,
                    details={'request_key': request_key, 'outcome': status}
                )
            return self._summary(row)

    def reconcile_read_only(self, actor, request_key: str) -> dict:
        self.tasks._owner(actor)
        self._key(request_key)
        # Defect 4: Require explicit enabled=True before any provider I/O
        if not self.enabled:
            raise Forbidden('Attio sync service is disabled')
        if self.client is None:
            raise Forbidden('Client is required for reconciliation')

        with connect(self.database_url) as conn:
            row = conn.execute('SELECT * FROM attio_sync_intents WHERE request_key=%s FOR UPDATE', (request_key,)).fetchone()
            if not row:
                raise NotFound('Attio sync intent not found')
            if row['status'] == 'prepared':
                raise Conflict('No sync attempt to reconcile')
            if row['status'] == 'linked':
                return self._summary(row)

            target = row['target']
            ws_slug, ws_id, obj_id = self._validate_client_metadata(target['object_slug'])
            if (ws_slug != target['workspace_slug'] or
                    ws_id != target['workspace_id'] or
                    obj_id != target['object_id']):
                raise Forbidden('Client account binding differs from prepared target')

            attempt_token_at_start = row['attempt_token']

            # Defect 5: Record durable read observation start order
            obs_id = conn.execute(
                """INSERT INTO attio_sync_observations (request_key, attempt_token)
                VALUES (%s, %s) RETURNING id""",
                (request_key, attempt_token_at_start)
            ).fetchone()['id']

            self.tasks.using(conn)._event(
                conn,
                actor,
                'attio_sync_read_started',
                None,
                'reading',
                'Scoped provider readback started',
                details={'request_key': request_key, 'observation_id': obs_id}
            )

        obj_slug = target['object_slug']
        fields = target['fields']
        receipt_json = None
        try:
            if obj_slug == 'companies':
                obs_receipt = self.client.find_company(fields['domain'])
            else:
                obs_receipt = self.client.find_person(fields['email'])

            if obs_receipt is not None:
                receipt_json = self._validate_receipt(
                    obs_receipt, obj_slug, target['workspace_id'], target['object_id'], created=False
                )
        except Exception:
            receipt_json = None

        with connect(self.database_url) as conn:
            conn.execute(
                """UPDATE attio_sync_observations
                SET result=%s, completed_at=clock_timestamp()
                WHERE id=%s""",
                (Jsonb(receipt_json if receipt_json else {'status':'unresolved'}), obs_id)
            )

            row = conn.execute('SELECT * FROM attio_sync_intents WHERE request_key=%s FOR UPDATE', (request_key,)).fetchone()
            if row['status'] == 'linked':
                return self._summary(row)
            if row['attempt_token'] != attempt_token_at_start:
                raise Conflict('Sync attempt token changed during reconciliation')

            latest_obs = conn.execute(
                """SELECT id FROM attio_sync_observations
                WHERE request_key=%s ORDER BY id DESC LIMIT 1""",
                (request_key,)
            ).fetchone()
            if latest_obs and latest_obs['id'] != obs_id:
                return self._summary(row)

            if receipt_json is None:
                return self._summary(row)

            row = conn.execute(
                """UPDATE attio_sync_intents
                SET status='linked', receipt=%s, reconciliation_source='identity_observation', updated_at=clock_timestamp()
                WHERE request_key=%s RETURNING *""",
                (Jsonb(receipt_json), request_key)
            ).fetchone()

            core = self.tasks.using(conn)
            task = core._task(conn, row['task_id'], lock=True)
            if task['status'] not in ('cancelled', 'done'):
                core._change(
                    conn,
                    task,
                    actor,
                    'attio_sync_reconciled',
                    'CRM identity resolved via read-only observation',
                    status='done',
                    result=Jsonb(self._summary(row))
                )
            else:
                core._event(
                    conn,
                    actor,
                    'attio_sync_late_reconciled',
                    task['status'],
                    task['status'],
                    'Late read-only resolution recorded without reopening terminal task',
                    task=task,
                    details={'request_key': request_key, 'receipt': receipt_json}
                )
            return self._summary(row)

