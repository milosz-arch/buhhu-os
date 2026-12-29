"""Explicit owner review of complete Apollo snapshots; no network/send capability.
A recorded review is not an atomic provider release grant. Fresh checking remains
subject to provider concurrent edits; production send remains disconnected.
"""
from dataclasses import asdict
from uuid import uuid4
from psycopg.types.json import Jsonb
from ..core import Conflict, InvalidInput, NotFound, task_uuid
from ..db import connect
from ..integrations.apollo_draft_check import DraftExpectation, check_draft
from .service import digest

class ApolloDraftReviews:
    def __init__(self,tasks):self.tasks=tasks

    def prepare(self,actor,*,source_task_id,expected,provider_draft):
        self.tasks._owner(actor)
        source_task_id=task_uuid(source_task_id)
        if type(expected) is not DraftExpectation:raise InvalidInput('Invalid draft expectation')
        checked=check_draft(provider_draft,expected=expected)
        if checked['status']!='snapshot_matches':raise Conflict('Provider draft does not match review content')
        snapshot=dict(action='apollo.review_draft',expectation=asdict(expected),
            apollo_message_id=checked['apollo_message_id'],snapshot_sha256=checked['snapshot_sha256'])
        fingerprint=digest(snapshot)
        with connect(self.tasks.database_url) as conn:
            core=self.tasks.using(conn);core.get(source_task_id)
            row=conn.execute('INSERT INTO apollo_draft_reviews(id,source_task_id,snapshot,digest) VALUES(%s,%s,%s,%s) RETURNING *',(uuid4(),source_task_id,Jsonb(snapshot),fingerprint)).fetchone()
            core._event(conn,actor,'apollo_draft_review_prepared',None,'review','Complete provider draft saved for explicit owner review',details={'review_id':str(row['id']),'digest':fingerprint})
            return self._view(row)

    @staticmethod
    def _view(row):
        return dict(review_id=str(row['id']),source_task_id=str(row['source_task_id']),
            snapshot=row['snapshot'],digest=row['digest'],decision=row['decision'],send_authorized=False)

    def pending(self,actor):
        self.tasks._owner(actor)
        with connect(self.tasks.database_url) as conn:
            rows=conn.execute("SELECT r.* FROM apollo_draft_reviews r WHERE r.decision IS NULL OR (r.decision='approve' AND NOT EXISTS (SELECT 1 FROM apollo_send_attempts a WHERE a.review_id=r.id AND a.status IN ('completed','failed'))) ORDER BY r.created_at,r.id LIMIT 101").fetchall()
            return dict(items=[self._view(row) for row in rows[:100]],has_more=len(rows)>100)

    def get(self,actor,review_id):
        self.tasks._owner(actor)
        with connect(self.tasks.database_url) as conn:
            row=conn.execute('SELECT * FROM apollo_draft_reviews WHERE id=%s',(task_uuid(review_id),)).fetchone()
            if not row:raise NotFound('Draft review not found')
            return self._view(row)

    def decide(self,actor,review_id,*,expected_digest,decision,reason):
        self.tasks._owner(actor)
        if decision not in ('approve','reject','changes_requested'):raise InvalidInput('Invalid draft decision')
        if type(reason) is not str or not reason.strip() or len(reason)>4000:raise InvalidInput('Bounded reason required')
        with connect(self.tasks.database_url) as conn:
            row=conn.execute('SELECT * FROM apollo_draft_reviews WHERE id=%s FOR UPDATE',(task_uuid(review_id),)).fetchone()
            if not row:raise NotFound('Draft review not found')
            if row['digest']!=expected_digest or digest(row['snapshot'])!=expected_digest:raise Conflict('Review snapshot changed')
            if row['decision'] is not None:raise Conflict('Draft review already decided')
            row=conn.execute('UPDATE apollo_draft_reviews SET decision=%s,reason=%s,decided_at=clock_timestamp() WHERE id=%s RETURNING *',(decision,reason,row['id'])).fetchone()
            self.tasks.using(conn)._event(conn,actor,'apollo_draft_review_decided','review',decision,'Owner reviewed exact Apollo snapshot; no send invoked',details={'review_id':str(row['id']),'digest':expected_digest})
            return self._view(row)

    def check_current(self,actor,review_id,*,provider_draft):
        review=self.get(actor,review_id)
        if review['decision']!='approve':raise Conflict('Exact Apollo review is not approved')
        checked=check_draft(provider_draft,expected=DraftExpectation(**review['snapshot']['expectation']))
        if (checked['status']!='snapshot_matches' or checked['snapshot_sha256']!=review['snapshot']['snapshot_sha256']):
            raise Conflict('Current provider draft differs from reviewed snapshot')
        return dict(review_id=review['review_id'],digest=review['digest'],snapshot_matches=True,send_authorized=False)
