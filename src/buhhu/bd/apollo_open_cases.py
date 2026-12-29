"""Bounded owner-only projection of existing local evidence, never a work queue.

No credentials, provider calls, commands or state transitions. `attempting`
means no recorded outcome, not proof that a worker is dead. Reply routing reuses
the existing passive router in the same read-only snapshot; it is optional and
limited to 100 stored messages. `scan_truncated` makes that limit explicit.
"""
from urllib.parse import urlencode

from ..core import InvalidInput
from ..db import connect
from .apollo_review_identity import ApolloReviewIdentityStore


class ApolloOpenCases:
    def __init__(self, tasks, *, reply_store=None, limit=100):
        if type(limit) is not int or not 1 <= limit <= 100:
            raise InvalidInput('Case limit must be between 1 and 100')
        if reply_store is not None and (type(reply_store) is not ApolloReviewIdentityStore
                or reply_store.tasks.database_url != tasks.database_url
                or reply_store.tasks.owner_id != tasks.owner_id):
            raise InvalidInput('Local passive reply store required')
        self.tasks, self.reply_store, self.limit = tasks, reply_store, limit

    def open_cases(self, actor):
        self.tasks._owner(actor)
        items = []
        bound = self.limit + 1

        def add(kind, identifier, timestamp, summary, path=None):
            items.append(dict(kind=kind, id=str(identifier), timestamp=timestamp.isoformat(),
                              summary=summary, action_path=path))

        with connect(self.tasks.database_url) as conn:
            conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
            for row in conn.execute("""SELECT review_id,status,updated_at FROM apollo_send_attempts
                    WHERE status IN ('uncertain','held','attempting')
                    ORDER BY updated_at DESC,review_id LIMIT %s""", (bound,)):
                text = ('Wysyłka wstrzymana przed żądaniem.' if row['status'] == 'held'
                        else 'Brak potwierdzonego wyniku próby wysyłki; bez automatycznego ponowienia.')
                add('send', row['review_id'], row['updated_at'], text,
                    '/apollo-review?' + urlencode(dict(id=str(row['review_id']))))

            for row in conn.execute("""SELECT f.task_id,f.request_key,f.updated_at FROM apollo_finish_intents f
                    LEFT JOIN LATERAL (SELECT result FROM apollo_finish_observations o
                        WHERE o.request_key=f.request_key ORDER BY id DESC LIMIT 1) o ON true
                    WHERE (f.status IN ('uncertain','attempting') OR (f.status='prepared' AND EXISTS
                        (SELECT 1 FROM audit_events a WHERE a.kind='apollo_finish_not_dispatched'
                         AND a.details->>'request_key'=f.request_key)))
                    AND (o.result->>'status' IS DISTINCT FROM 'finished_observed')
                    ORDER BY f.updated_at DESC,f.task_id LIMIT %s""", (bound,)):
                add('sequence_finish', row['task_id'], row['updated_at'],
                    'Zakończenie sekwencji wymaga wyjaśnienia; brak potwierdzenia zakończenia.',
                    '/apollo-finishes')

            for row in conn.execute("""SELECT task_id,updated_at FROM attio_sync_intents
                    WHERE status<>'linked' ORDER BY updated_at DESC,task_id LIMIT %s""", (bound,)):
                add('attio_sync', row['task_id'], row['updated_at'],
                    'Synchronizacja z CRM nie ma potwierdzonego powiązania.')

            for row in conn.execute("""SELECT s.review_id,s.updated_at FROM apollo_send_attempts s
                    WHERE s.status='completed' AND s.updated_at < transaction_timestamp()-interval '30 minutes'
                    AND NOT EXISTS (SELECT 1 FROM apollo_review_identities i WHERE i.review_id=s.review_id)
                    ORDER BY s.updated_at DESC,s.review_id LIMIT %s""", (bound,)):
                add('sent_identity', row['review_id'], row['updated_at'],
                    'Od ponad 30 minut brakuje zapisanych identyfikatorów wysłanej wiadomości.',
                    '/apollo-review?' + urlencode(dict(id=str(row['review_id']))))

            for claim_kind, outcome_kind, group_key, kind, success, summary, path in (
                    ('apollo_outreach_intake_claimed', 'apollo_outreach_intake_outcome', 'request_key',
                     'draft', 'prepared', 'Niepotwierdzony wynik przygotowania draftu.', '/apollo-outreach'),
                    ('attio_reply_note_claimed', 'attio_reply_note_outcome', 'source_event_id',
                     'crm_note', 'created', 'Niepotwierdzony zapis notatki w CRM.', '/apollo-crm-history'),
                    ('attio_event_note_claimed', 'attio_event_note_outcome', 'source_event_id',
                     'crm_note', 'created', 'Niepotwierdzony zapis notatki w CRM.', '/apollo-crm-history')):
                # Latest explicit attempt per source; a successful retry after proven
                # non-dispatch closes the older case. No payload is projected.
                rows = conn.execute("""WITH keyed AS (
                        SELECT id,recorded_at,details,details->>'workspace_id' AS workspace,
                            details->>%s AS case_source FROM audit_events WHERE kind=%s), latest AS (
                        SELECT DISTINCT ON (workspace,case_source) id,recorded_at,details
                        FROM keyed ORDER BY workspace,case_source,id DESC)
                    SELECT c.id,c.recorded_at FROM latest c
                    LEFT JOIN LATERAL (SELECT count(*) AS n,min(details->>'status') AS status,
                        bool_and(details->>'target_sha256'=c.details->>'target_sha256') AS exact
                        FROM audit_events o WHERE o.kind=%s AND o.details->>'claim_id'=c.id::text) o ON true
                    WHERE (o.n=1 AND o.status=%s AND o.exact IS TRUE) IS NOT TRUE
                    ORDER BY c.recorded_at DESC,c.id LIMIT %s""",
                    (group_key, claim_kind, outcome_kind, success, bound))
                for row in rows:
                    add(kind, row['id'], row['recorded_at'], summary, path)

            scan_truncated = False
            if self.reply_store is not None:
                rows = conn.execute("""SELECT event_key,recorded_at FROM inbound_messages
                    WHERE mailbox_id=%s ORDER BY recorded_at DESC,event_key LIMIT 101""",
                    (self.reply_store.mailbox,)).fetchall()
                scan_truncated = len(rows) > 100
                for row in rows[:100]:
                    route = self.reply_store._route_reply(conn, actor, event_key=row['event_key'])
                    if route['route']['status'] != 'candidate':
                        add('unmatched_reply', row['event_key'], row['recorded_at'],
                            'Odebrana wiadomość nie ma jednoznacznego, zweryfikowanego dopasowania.',
                            '/apollo-reply?' + urlencode(dict(event_key=row['event_key'])))

        items.sort(key=lambda item: (item['timestamp'], item['kind'], item['id']), reverse=True)
        return dict(items=items[:self.limit], limit=self.limit, has_more=len(items) > self.limit,
                    scan_truncated=scan_truncated, replies_checked=self.reply_store is not None)
