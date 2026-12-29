"""Durable single-attempt execution boundary used by the opt-in review runtime.
Injected transport is trusted production code, not an untrusted plugin. Fresh
snapshot comparison cannot prevent an external concurrent edit before send_now.
This service does not turn an old simulation approval into send permission.
"""
from uuid import uuid4
from ..core import Conflict,Forbidden,NotFound,InvalidInput,task_uuid
from ..db import connect
from ..integrations.apollo_sequence_stop import NotDispatched
from .apollo_draft_reviews import ApolloDraftReviews
from .service import digest

class ApolloSendAttempts:
    def __init__(self,tasks,*,transport=None,enabled=False,send_policy=None):
        if type(enabled) is not bool:raise InvalidInput('enabled must be boolean')
        if send_policy is not None and not callable(send_policy):raise InvalidInput('Invalid send policy checker')
        self.tasks=tasks;self.transport=transport;self.enabled=enabled;self.send_policy=send_policy
        self.reviews=ApolloDraftReviews(tasks)

    def _check_policy(self,conn,actor,review):
        # Trusted integration must use this transaction and read durable BD state.
        # None is permitted only at this injected executor layer for fake transports;
        # the live ApolloRuntime rejects missing campaign integration.
        if self.send_policy is None:return
        try:
            allowed=self.send_policy(conn=conn,actor=actor,review=dict(review))
        except Exception:
            raise Forbidden('Campaign eligibility check failed') from None
        if allowed is not True:raise Forbidden('Campaign eligibility not established')

    @staticmethod
    def _view(row):
        return dict(review_id=str(row['review_id']),status=row['status'],retry_allowed=False,
                    delivery_confirmed=False,inbox_placement_confirmed=False)

    @staticmethod
    def _require_grant(conn,actor,review_id,expected_digest):
        row=conn.execute('SELECT *,expires_at>clock_timestamp() AS valid FROM apollo_send_grants WHERE review_id=%s FOR UPDATE',(review_id,)).fetchone()
        if (not row or row['owner_id']!=actor.label or row['review_digest']!=expected_digest
                or row['revoked_at'] is not None or not row['valid']):
            raise Forbidden('Missing expired or revoked release grant')

    def get(self,actor,review_id):
        self.tasks._owner(actor)
        with connect(self.tasks.database_url) as conn:
            row=conn.execute('SELECT * FROM apollo_send_attempts WHERE review_id=%s',(task_uuid(review_id),)).fetchone()
            if not row:raise NotFound('Send attempt not found')
            return self._view(row)

    def run_once(self,actor,review_id,*,expected_digest):
        self.tasks._owner(actor);review_id=task_uuid(review_id)
        transport=self.transport
        if not self.enabled or transport is None or transport.allow_send is not True:
            raise Forbidden('Apollo execution disabled')
        token=uuid4()
        with connect(self.tasks.database_url) as conn:
            review=conn.execute('SELECT * FROM apollo_draft_reviews WHERE id=%s FOR UPDATE',(review_id,)).fetchone()
            if not review:raise NotFound('Draft review not found')
            if (review['decision']!='approve' or review['digest']!=expected_digest
                    or digest(review['snapshot'])!=expected_digest):raise Conflict('Exact review not approved')
            existing=conn.execute('SELECT * FROM apollo_send_attempts WHERE review_id=%s',(review_id,)).fetchone()
            if existing:return self._view(existing)
            self._require_grant(conn,actor,review_id,expected_digest)
            self._check_policy(conn,actor,review)
            source=self.tasks.using(conn)._task(conn,review['source_task_id'],lock=True)
            if source['status'] in ('cancelled','done'):raise Conflict('Source task terminal')
            expected=review['snapshot']['expectation']
            if (transport.expected_email!=expected['sender'] or transport.user_id!=expected['user_id']
                    or transport.email_account_id!=expected['email_account_id']):raise Forbidden('Transport account mismatch')
            message_id=review['snapshot']['apollo_message_id']
            # Serialize independent reviews of the same provider message.
            conn.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,0))',('apollo-send:'+message_id,))
            if conn.execute('SELECT 1 FROM apollo_send_attempts WHERE apollo_message_id=%s',(message_id,)).fetchone():
                raise Conflict('Provider message already attempted')
            conn.execute("INSERT INTO apollo_send_attempts(review_id,apollo_message_id,review_digest,attempt_token,status) VALUES(%s,%s,%s,%s,'attempting')",(review_id,message_id,expected_digest,token))
            self.tasks.using(conn)._event(conn,actor,'apollo_send_claimed',None,'attempting','Single attempt committed before provider I/O',details={'review_id':str(review_id),'digest':expected_digest})
        # No DB locks held during trusted transport calls. No retry on any error.
        try:
            current=transport.read_draft(message_id)
            self.reviews.check_current(actor,review_id,provider_draft=current)
        except Exception:
            return self._save(actor,review_id,token,'held')
        try:
            # Recheck revocation/expiry and source cancellation after draft read.
            # An external revoke after this transaction cannot recall a send.
            with connect(self.tasks.database_url) as conn:
                conn.execute('SELECT id FROM apollo_draft_reviews WHERE id=%s FOR UPDATE',(review_id,))
                self._require_grant(conn,actor,review_id,expected_digest)
                self._check_policy(conn,actor,review)
                source=self.tasks.using(conn)._task(conn,review['source_task_id'],lock=True)
                if source['status'] in ('cancelled','done'):raise Conflict('Source task terminal')
        except Exception:
            return self._save(actor,review_id,token,'held')
        try:
            ack=transport.send_now(message_id)
            accepted=type(ack) is dict and ack.get('id')==message_id and ack.get('status') in ('scheduled','completed')
        except NotDispatched:
            # The final recheck failed before send_now: not sent, and still no retry.
            return self._save(actor,review_id,token,'held')
        except Exception:
            accepted=False
        return self._save(actor,review_id,token,'accepted' if accepted else 'uncertain')

    def _save(self,actor,review_id,token,status):
        with connect(self.tasks.database_url) as conn:
            row=conn.execute('SELECT * FROM apollo_send_attempts WHERE review_id=%s FOR UPDATE',(review_id,)).fetchone()
            if row['attempt_token']!=token:raise Conflict('Attempt ownership changed')
            if row['status']!='attempting':return self._view(row)
            row=conn.execute('UPDATE apollo_send_attempts SET status=%s,updated_at=clock_timestamp() WHERE review_id=%s RETURNING *',(status,review_id)).fetchone()
            self.tasks.using(conn)._event(conn,actor,'apollo_send_outcome','attempting',status,'Provider outcome recorded; no automatic resubmission',details={'review_id':str(review_id)})
            return self._view(row)

    def observe(self,actor,review_id):
        self.tasks._owner(actor);review_id=task_uuid(review_id)
        if not self.enabled or self.transport is None or self.transport.allow_send is not True:
            raise Forbidden('Apollo execution disabled')
        review=self.reviews.get(actor,review_id)
        expected=review['snapshot']['expectation']
        if (self.transport.expected_email!=expected['sender'] or self.transport.user_id!=expected['user_id']
                or self.transport.email_account_id!=expected['email_account_id']):raise Forbidden('Transport account mismatch')
        current=self.get(actor,review_id)
        if current['status'] not in ('attempting','uncertain','accepted'):return current
        message_id=review['snapshot']['apollo_message_id']
        try:
            observation=self.transport.read_send_status(message_id)
        except Exception:return current
        if type(observation) is not dict or observation.get('id')!=message_id:return current
        status=observation.get('status')
        if status not in ('completed','failed'):return current
        with connect(self.tasks.database_url) as conn:
            row=conn.execute('SELECT * FROM apollo_send_attempts WHERE review_id=%s FOR UPDATE',(review_id,)).fetchone()
            if row['status'] not in ('attempting','uncertain','accepted'):return self._view(row)
            row=conn.execute('UPDATE apollo_send_attempts SET status=%s,updated_at=clock_timestamp() WHERE review_id=%s RETURNING *',(status,review_id)).fetchone()
            self.tasks.using(conn)._event(conn,actor,'apollo_send_observed',current['status'],status,'Provider status only; not proof of delivery or approved content',details={'review_id':str(review_id)})
            return self._view(row)
