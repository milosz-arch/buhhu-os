"""Durable recipient checks for Apollo reviews, bound to existing Attio receipts.

No provider I/O, CRM entity copies, legal conclusions or send authority. Owner
qualification uses the already established CHECKS contract; release is separate.
New controls start paused. Suppression cannot be cleared by qualification/resume.
"""
from psycopg.types.json import Jsonb
from ..core import Conflict, Forbidden, InvalidInput, NotFound, task_uuid, utc_datetime
from ..db import connect
from ..integrations.attio_records import _uuid
from ..integrations.apollo_sequence_stop import _email
from .service import CHECKS, digest


class ApolloRecipientPolicy:
    def __init__(self,tasks,*,workspace_id):
        self.tasks=tasks
        self.workspace_id=_uuid(workspace_id)

    @staticmethod
    def _reason(value):
        if type(value) is not str or not value.strip() or len(value)>4000:
            raise InvalidInput('Bounded reason required')
        return value

    @staticmethod
    def _key(value):
        if type(value) is not str or not 1<=len(value)<=200:
            raise InvalidInput('Invalid sync key')
        return value

    def _identities(self,conn,company_key,person_key):
        company=conn.execute('SELECT * FROM attio_sync_intents WHERE request_key=%s',(company_key,)).fetchone()
        person=conn.execute('SELECT * FROM attio_sync_intents WHERE request_key=%s',(person_key,)).fetchone()
        for row,slug in ((company,'companies'),(person,'people')):
            if (not row or row['object_slug']!=slug or row['status']!='linked'
                or str(row['workspace_id'])!=self.workspace_id or not row['receipt']
                or row['target_sha256']!=digest(row['target'])):
                raise Forbidden('Verified Attio identity required')
            receipt=row['receipt']
            if (receipt.get('workspace_id')!=self.workspace_id
                or receipt.get('object_slug')!=slug
                or receipt.get('object_id')!=str(row['object_id'])
                or type(receipt.get('created')) is not bool):
                raise Forbidden('Attio receipt mismatch')
            _uuid(receipt.get('record_id'))
        if person['target']['fields'].get('company_record_id')!=company['receipt']['record_id']:
            raise Forbidden('Attio target company mismatch')
        if _email(person['target']['fields'].get('email'))!=_email(person['natural_key']):
            raise Forbidden('Attio recipient mismatch')
        return company,person

    def _controls(self,conn,person_key):
        row=conn.execute('SELECT company_sync_key FROM apollo_recipient_controls WHERE person_sync_key=%s',(person_key,)).fetchone()
        if not row:raise NotFound('Recipient controls not prepared')
        company=conn.execute('SELECT * FROM apollo_company_controls WHERE company_sync_key=%s FOR UPDATE',(row['company_sync_key'],)).fetchone()
        person=conn.execute('SELECT *,valid_until>clock_timestamp() AS fresh FROM apollo_recipient_controls WHERE person_sync_key=%s FOR UPDATE',(person_key,)).fetchone()
        if not company or not person:raise Forbidden('Recipient controls unavailable')
        if str(company['workspace_id'])!=self.workspace_id or str(person['workspace_id'])!=self.workspace_id:
            raise Forbidden('Recipient workspace mismatch')
        return company,person

    def _audit(self,conn,actor,kind,reason,**details):
        self.tasks.using(conn)._event(conn,actor,kind,None,'recorded',reason,details=details)

    def prepare(self,actor,*,company_sync_key,person_sync_key,reason):
        self.tasks._owner(actor);reason=self._reason(reason)
        company_sync_key=self._key(company_sync_key);person_sync_key=self._key(person_sync_key)
        with connect(self.tasks.database_url) as conn:
            company_identity,person_identity=self._identities(conn,company_sync_key,person_sync_key)
            company_record_id=company_identity['receipt']['record_id']
            person_record_id=person_identity['receipt']['record_id']
            recipient=_email(person_identity['natural_key'])
            conn.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,0))',('apollo-policy:'+self.workspace_id,))
            collision=conn.execute('SELECT 1 FROM apollo_company_controls WHERE workspace_id=%s AND company_record_id=%s AND company_sync_key<>%s',(self.workspace_id,company_record_id,company_sync_key)).fetchone()
            if collision:raise Conflict('Company control already bound through another sync key')
            collision=conn.execute('SELECT 1 FROM apollo_recipient_controls WHERE workspace_id=%s AND (person_record_id=%s OR recipient=%s) AND person_sync_key<>%s',(self.workspace_id,person_record_id,recipient,person_sync_key)).fetchone()
            if collision:raise Conflict('Recipient control already bound through another sync key')
            conn.execute('INSERT INTO apollo_company_controls(company_sync_key,workspace_id,company_record_id,reason) VALUES(%s,%s,%s,%s) ON CONFLICT DO NOTHING',(company_sync_key,self.workspace_id,company_record_id,reason))
            conn.execute('SELECT company_sync_key FROM apollo_company_controls WHERE company_sync_key=%s FOR UPDATE',(company_sync_key,))
            row=conn.execute('SELECT * FROM apollo_recipient_controls WHERE person_sync_key=%s FOR UPDATE',(person_sync_key,)).fetchone()
            if row:
                if (row['company_sync_key']!=company_sync_key or str(row['workspace_id'])!=self.workspace_id or str(row['person_record_id'])!=person_record_id or row['recipient']!=recipient):raise Conflict('Immutable recipient identity differs')
                return {'prepared':True,'state':row['state']}
            conn.execute('INSERT INTO apollo_recipient_controls(person_sync_key,company_sync_key,workspace_id,person_record_id,recipient,reason) VALUES(%s,%s,%s,%s,%s,%s)',(person_sync_key,company_sync_key,self.workspace_id,person_record_id,recipient,reason))
            self._audit(conn,actor,'apollo_recipient_prepared',reason,person_sync_key=person_sync_key,company_sync_key=company_sync_key)
            return {'prepared':True,'state':'paused'}

    def qualify(self,actor,person_sync_key,*,checks,valid_until,reason):
        self.tasks._owner(actor)
        with connect(self.tasks.database_url) as conn:
            return self._qualify_in_transaction(conn,actor,person_sync_key,checks=checks,valid_until=valid_until,reason=reason)

    def _qualify_in_transaction(self,conn,actor,person_sync_key,*,checks,valid_until,reason,qualification_task_id=None,qualification_fingerprint=None):
        self.tasks._owner(actor);reason=self._reason(reason);person_sync_key=self._key(person_sync_key)
        if type(checks) is not dict or set(checks)!=CHECKS or any(type(v) is not bool for v in checks.values()):
            raise InvalidInput('All established eligibility checks must be explicit booleans')
        expiry=utc_datetime(valid_until)
        if expiry is None:raise InvalidInput('Explicit eligibility expiry required')
        company,person=self._controls(conn,person_sync_key)
        self._identities(conn,person['company_sync_key'],person_sync_key)
        if not conn.execute('SELECT %s>clock_timestamp() AS future',(expiry,)).fetchone()['future']:
            raise InvalidInput('Future eligibility expiry required')
        conn.execute('UPDATE apollo_recipient_controls SET checks=%s,valid_until=%s,reason=%s,qualification_task_id=%s,qualification_fingerprint=%s,updated_at=clock_timestamp() WHERE person_sync_key=%s',(Jsonb(checks),expiry,reason,qualification_task_id,qualification_fingerprint,person_sync_key))
        self._audit(conn,actor,'apollo_recipient_qualified',reason,person_sync_key=person_sync_key,checks=checks,valid_until=expiry.isoformat(),qualification_task_id=str(qualification_task_id) if qualification_task_id else None)
        return {'recorded':True,'send_authorized':False}

    def set_state(self,actor,person_sync_key,*,state,reason):
        self.tasks._owner(actor);reason=self._reason(reason);person_sync_key=self._key(person_sync_key)
        if type(state) is not str or state not in ('active','paused','stopped','human_owned'):raise InvalidInput('Invalid recipient state')
        with connect(self.tasks.database_url) as conn:
            return self._set_state_in_transaction(conn,actor,person_sync_key,state=state,reason=reason)

    def _set_state_in_transaction(self,conn,actor,person_sync_key,*,state,reason):
        self._controls(conn,person_sync_key)
        conn.execute('UPDATE apollo_recipient_controls SET state=%s,reason=%s,updated_at=clock_timestamp() WHERE person_sync_key=%s',(state,reason,person_sync_key))
        self._audit(conn,actor,'apollo_recipient_state',reason,person_sync_key=person_sync_key,state=state)
        return {'state':state,'send_authorized':False}

    def suppress(self,actor,person_sync_key,*,scope,reason):
        self.tasks._owner(actor);reason=self._reason(reason);person_sync_key=self._key(person_sync_key)
        if scope not in ('company','contact'):raise InvalidInput('Invalid suppression scope')
        with connect(self.tasks.database_url) as conn:
            company,person=self._controls(conn,person_sync_key)
            if scope=='company':
                conn.execute('UPDATE apollo_company_controls SET suppressed=true,reason=%s,updated_at=clock_timestamp() WHERE company_sync_key=%s',(reason,person['company_sync_key']))
            else:
                conn.execute('UPDATE apollo_recipient_controls SET suppressed=true,reason=%s,updated_at=clock_timestamp() WHERE person_sync_key=%s',(reason,person_sync_key))
            self._audit(conn,actor,'apollo_recipient_suppressed',reason,person_sync_key=person_sync_key,scope=scope)
        return {'suppressed':True,'provider_stop_confirmed':False}

    def bind_review(self,actor,review_id,*,person_sync_key,expected_digest,reason):
        self.tasks._owner(actor);review_id=task_uuid(review_id);person_sync_key=self._key(person_sync_key);reason=self._reason(reason)
        with connect(self.tasks.database_url) as conn:
            review=conn.execute('SELECT * FROM apollo_draft_reviews WHERE id=%s FOR UPDATE',(review_id,)).fetchone()
            if not review:raise NotFound('Review not found')
            if review['digest']!=expected_digest or digest(review['snapshot'])!=expected_digest:raise Conflict('Exact review mismatch')
            company,person=self._controls(conn,person_sync_key)
            _,identity=self._identities(conn,person['company_sync_key'],person_sync_key)
            if (_email(review['snapshot']['expectation']['recipient'])!=_email(identity['natural_key'])
                or review['source_task_id']!=identity['source_task_id']):
                raise Forbidden('Review recipient or source differs from Attio context')
            row=conn.execute('SELECT * FROM apollo_review_recipients WHERE review_id=%s',(review_id,)).fetchone()
            if row:
                if row['person_sync_key']!=person_sync_key or row['review_digest']!=expected_digest:raise Conflict('Immutable review recipient differs')
                return {'bound':True,'send_authorized':False}
            if conn.execute('SELECT 1 FROM apollo_send_attempts WHERE review_id=%s',(review_id,)).fetchone():raise Conflict('Attempt already exists')
            conn.execute('INSERT INTO apollo_review_recipients(review_id,person_sync_key,review_digest) VALUES(%s,%s,%s)',(review_id,person_sync_key,expected_digest))
            self._audit(conn,actor,'apollo_review_recipient_bound',reason,review_id=str(review_id),person_sync_key=person_sync_key,digest=expected_digest)
        return {'bound':True,'send_authorized':False}

    def activate_for_review(self,actor,review_id,*,expected_digest,reason):
        """Owner step paused -> active for a fully qualified exact review. Never resumes a
        stopped or taken-over conversation and never grants a send."""
        self.tasks._owner(actor);review_id=task_uuid(review_id);reason=self._reason(reason)
        with connect(self.tasks.database_url) as conn:
            review=conn.execute('SELECT * FROM apollo_draft_reviews WHERE id=%s FOR UPDATE',(review_id,)).fetchone()
            if not review:raise NotFound('Review not found')
            if review['digest']!=expected_digest:raise Conflict('Stale activation review')
            self(conn=conn,actor=actor,review=review,allow_paused=True)
            binding=conn.execute('SELECT person_sync_key FROM apollo_review_recipients WHERE review_id=%s',(review_id,)).fetchone()
            return self._set_state_in_transaction(conn,actor,binding['person_sync_key'],state='active',reason=reason)

    def __call__(self,*,conn,actor,review,allow_paused=False):
        self.tasks._owner(actor)
        binding=conn.execute('SELECT * FROM apollo_review_recipients WHERE review_id=%s',(review['id'],)).fetchone()
        if not binding or binding['review_digest']!=review['digest'] or digest(review['snapshot'])!=review['digest']:
            raise Forbidden('Exact recipient binding unavailable')
        company,person=self._controls(conn,binding['person_sync_key'])
        company_identity,identity=self._identities(conn,person['company_sync_key'],person['person_sync_key'])
        if (str(company['workspace_id'])!=self.workspace_id or str(person['workspace_id'])!=self.workspace_id
            or str(company['company_record_id'])!=company_identity['receipt']['record_id']
            or str(person['person_record_id'])!=identity['receipt']['record_id']
            or person['recipient']!=_email(identity['natural_key'])):raise Forbidden('Immutable recipient identity changed')
        if (_email(identity['natural_key'])!=_email(review['snapshot']['expectation']['recipient'])
            or identity['source_task_id']!=review['source_task_id']):raise Forbidden('Recipient context mismatch')
        if person['qualification_task_id'] is not None:
            task=conn.execute('SELECT * FROM tasks WHERE id=%s',(person['qualification_task_id'],)).fetchone()
            receipt=conn.execute('SELECT * FROM executions WHERE task_id=%s',(person['qualification_task_id'],)).fetchone()
            if (not task or task['status'] not in ('review','done') or task['approval']!='approved'
                or not receipt or receipt['status']!='succeeded' or receipt['result']!=task['result']
                or receipt['evidence']!=task['evidence']
                or digest({'result':task['result'],'evidence':task['evidence']})!=person['qualification_fingerprint']):
                raise Forbidden('Qualification source changed or withdrawn')
        if company['suppressed'] or person['suppressed']:raise Forbidden('Recipient suppressed')
        if person['state']!='active' and not (allow_paused and person['state']=='paused'):raise Forbidden('Recipient paused stopped or human owned')
        if set(person['checks'])!=CHECKS or any(v is not True for v in person['checks'].values()) or person['fresh'] is not True:
            raise Forbidden('Unknown failed or expired eligibility')
        return True


    def inspect_review(self,actor,review_id):
        """Point-in-time local projection only; never provider I/O or send authority."""
        self.tasks._owner(actor);review_id=task_uuid(review_id)
        with connect(self.tasks.database_url) as conn:
            review=conn.execute('SELECT * FROM apollo_draft_reviews WHERE id=%s',(review_id,)).fetchone()
            if not review:raise NotFound('Review not found')
            try:
                self(conn=conn,actor=actor,review=review)
            except (Forbidden,NotFound) as error:
                reasons={
                    'Exact recipient binding unavailable':'binding_missing',
                    'Recipient suppressed':'suppressed',
                    'Recipient paused stopped or human owned':'conversation_stopped',
                    'Unknown failed or expired eligibility':'eligibility_missing_or_expired',
                    'Qualification source changed or withdrawn':'qualification_source_stale',
                }
                result=dict(eligible=False,reason=reasons.get(str(error),'identity_unverified'),send_authorized=False)
                if result['reason']=='conversation_stopped':
                    try:
                        self(conn=conn,actor=actor,review=review,allow_paused=True)
                        result['can_activate']=True
                    except (Forbidden,NotFound):pass
                return result
            return dict(eligible=True,reason='eligible',send_authorized=False)
