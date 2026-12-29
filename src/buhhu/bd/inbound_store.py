"""Atomic inbound evidence and existing-Core work creation.

No provider calls, business intent classification, company matching, outbound
permission or checkpoint advancement. A staged message is not a handled reply.
"""
from dataclasses import dataclass
import hashlib
import json
import re

from psycopg.types.json import Jsonb

from ..core import Actor, Forbidden
from ..db import connect
from ..integrations.gmail_event_plan import build_event_key, plan_inbound_batch
from ..integrations.gmail_raw_adapter import decode_gmail_raw
from ..integrations.inbound_pipeline import PipelineInputError, prepare_gmail_batch
from ..integrations.reply_routing import propose_reply_route, RoutingInputError


@dataclass(frozen=True)
class IngestionReceipt:
    inserted_keys: tuple[str, ...]
    rejected_keys: tuple[str, ...]
    duplicate_keys: tuple[str, ...]
    conflict_fingerprints: tuple[str, ...]
    created_task_ids: tuple[str, ...]
    held_keys: tuple[str, ...]


class InboundStore:
    def __init__(self, tasks):
        self.tasks = tasks
        self.database_url = tasks.database_url

    def ingest_gmail_batch(self, actor, *, mailbox_id, responses):
        if not isinstance(actor, Actor) or actor != Actor(self.tasks.owner_id, 'human'):
            raise Forbidden('Only the configured owner may stage inbound evidence')
        if type(responses) is not list:
            raise PipelineInputError('ERR_BATCH_TYPE')
        if len(responses) > 100:
            raise PipelineInputError('ERR_BATCH_LIMIT')
        # Validate even an empty batch's configured mailbox before opening a DB.
        build_event_key(mailbox_id, 'identity-check')
        envelopes = [decode_gmail_raw(mailbox_id, item) for item in responses]
        plan_inbound_batch(envelopes, {})  # Enforce total decoded limit before transaction.
        keys = list(dict.fromkeys(build_event_key(mailbox_id, e['provider_message_id']) for e in envelopes))
        with connect(self.database_url) as conn:
            # Same-mailbox workers serialize planning and committing. Hash collisions
            # only cause extra serialization; uniqueness constraints remain authority.
            conn.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))',
                         ('inbound:gmail:' + mailbox_id,))
            persisted = {row['event_key']: row['raw_sha256'] for row in conn.execute(
                'SELECT event_key,raw_sha256 FROM inbound_messages WHERE event_key = ANY(%s)', (keys,))}
            # An unresolved provider conflict must not pick a winner just because
            # a later poll happens to contain only one of its variants.
            held = {row['event_key'] for row in conn.execute(
                'SELECT DISTINCT event_key FROM inbound_content_conflicts WHERE event_key = ANY(%s)', (keys,))}
            eligible = [item for item, envelope in zip(responses, envelopes)
                        if build_event_key(mailbox_id, envelope['provider_message_id']) not in held]
            prepared = prepare_gmail_batch(mailbox_id, eligible, persisted)
            tasks = self.tasks.using(conn)
            created, inserted, rejected, conflicts = [], [], [], []

            def work(title, event_key):
                # Technical processing task, not an extra founder approval or send grant.
                task = tasks.create(actor, title=title,
                    description='Inbound evidence reference: ' + event_key +
                    '\nNo sending authority. Match or diagnose using existing workflow.',
                    approval_required=False)
                created.append(str(task['id']))
                return task['id']

            candidates = {item.event.event_key: item for item in prepared.candidates}
            errors = {item.event_key: item for item in prepared.rejected}
            # Only new unique events are persisted; reconstruct original bytes for
            # parser rejections without trusting caller-created dataclass objects.
            unique = plan_inbound_batch([decode_gmail_raw(mailbox_id, item) for item in eligible], persisted).events
            for event in unique:
                error = errors.get(event.event_key)
                status = 'parse_rejected' if error else 'awaiting_matching'
                task_id = work('Diagnose inbound MIME failure' if error else 'Match inbound message to company and thread', event.event_key)
                warnings = [] if error else list(candidates[event.event_key].parsed.warnings)
                conn.execute('''INSERT INTO inbound_messages
                    (event_key,provider,mailbox_id,provider_message_id,thread_id,raw_sha256,
                     raw_message,preparation_status,parse_error,warnings,task_id)
                    VALUES (%s,'gmail',%s,%s,%s,%s,%s,%s,%s,%s,%s)''',
                    (event.event_key, mailbox_id, event.provider_message_id, event.thread_id,
                     event.raw_sha256, event.raw_message, status, error.code if error else None,
                     Jsonb(warnings), task_id))
                (rejected if error else inserted).append(event.event_key)
                tasks._event(conn, actor, 'inbound_staged', None, status,
                    'Provider evidence and technical work stored atomically',
                    details={'event_key': event.event_key, 'raw_sha256': event.raw_sha256,
                             'task_id': str(task_id)})

            for conflict in prepared.conflicts:
                fingerprint = hashlib.sha256(json.dumps(
                    [conflict.event_key, sorted(conflict.observed_hashes)], separators=(',', ':')).encode()).hexdigest()
                conflicts.append(fingerprint)
                if conn.execute('SELECT 1 FROM inbound_content_conflicts WHERE event_key=%s AND fingerprint=%s',
                                (conflict.event_key, fingerprint)).fetchone():
                    continue
                task_id = work('Diagnose inbound provider content conflict', conflict.event_key)
                conn.execute('''INSERT INTO inbound_content_conflicts
                    (event_key,fingerprint,mailbox_id,observed_hashes,task_id) VALUES (%s,%s,%s,%s,%s)''',
                    (conflict.event_key, fingerprint, mailbox_id, Jsonb(list(conflict.observed_hashes)), task_id))
                tasks._event(conn, actor, 'inbound_content_conflict', None, 'unresolved',
                    'Conflicting content recorded without replacing evidence',
                    details={'event_key': conflict.event_key, 'fingerprint': fingerprint,
                             'task_id': str(task_id)})
            return IngestionReceipt(tuple(inserted), tuple(rejected), prepared.duplicate_keys,
                                    tuple(conflicts), tuple(created), tuple(key for key in keys if key in held))


    def propose_reply_route(self, actor, *, event_key, outbound_index):
        """Read-only routing proposal from immutable staged provider evidence.

        Does not complete the technical task, authenticate the sender, persist a
        binding or stop any sequence. Index provenance remains caller-owned until
        a verified provider identity ledger is integrated. Conflicted evidence
        never reaches the routing candidate module.
        """
        self.tasks._owner(actor)
        if type(event_key) is not str or not re.fullmatch(r'gmail-inbound:[0-9a-f]{64}', event_key):
            raise RoutingInputError('ERR_INVALID_EVENT_KEY')
        with connect(self.database_url) as conn:
            conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
            item = conn.execute("""SELECT m.*, EXISTS(SELECT 1 FROM inbound_content_conflicts c
                WHERE c.event_key=m.event_key) AS has_conflict
                FROM inbound_messages m WHERE m.event_key=%s""", (event_key,)).fetchone()
            if item is None:
                raise RoutingInputError('ERR_STAGED_EVENT_NOT_FOUND')
            if item['has_conflict']:
                route = {'status': 'held', 'reason': 'unresolved_provider_content_conflict',
                         'candidates': [], 'warnings': []}
            elif item['preparation_status'] == 'parse_rejected':
                route = {'status': 'held', 'reason': 'stored_parse_rejection',
                         'candidates': [], 'warnings': []}
            else:
                route = propose_reply_route(bytes(item['raw_message']),
                    mailbox_id=item['mailbox_id'], provider_thread_id=item['thread_id'],
                    outbound_index=outbound_index)
            return {'event_key': event_key, 'raw_sha256': item['raw_sha256'],
                    'task_id': str(item['task_id']), 'route': route,
                    'business_processed': False, 'stop_requested': False}
