"""Durable single-attempt Apollo finish intent, linked to Core tasks.

Explicit runtime execution may invoke this service. Transport effects occur only
AFTER the claim transaction commits; requested is never confirmed stopped.
"""
import hashlib
import json
import re
from uuid import uuid4
from psycopg.types.json import Jsonb

from ..core import Conflict,Forbidden,InvalidInput,NotFound,task_uuid
from ..db import connect
from ..integrations.apollo_sequence_stop import _email,_id,FinishRequestReceipt,NotDispatched,UNCERTAIN_CODES


class ApolloFinishIntents:
    def __init__(self,tasks,*,transport=None,enabled=False):
        if type(enabled) is not bool:raise InvalidInput('enabled must be boolean')
        self.tasks=tasks;self.database_url=tasks.database_url
        self.transport=transport;self.enabled=enabled

    @staticmethod
    def _key(key):
        if (type(key) is not str or not 1<=len(key)<=200 or not key.isascii()
                or any(ord(c)<33 or ord(c)>126 for c in key)):
            raise InvalidInput('Invalid request key')
        return key

    @staticmethod
    def _summary(row):
        return {'request_key':row['request_key'],'task_id':str(row['task_id']),
                'source_task_id':str(row['source_task_id']),'status':row['status'],
                'job_id':row['job_id'],'stop_confirmed':False,'retry_allowed':False}

    def prepare(self,actor,*,request_key,source_task_id,account_email,team_id,
                sequence_id,contact_id,contact_email,reason):
        self.tasks._owner(actor);self._key(request_key);source_task_id=task_uuid(source_task_id)
        if type(reason) is not str or not reason.strip() or len(reason)>2000:
            raise InvalidInput('A bounded stop reason is required')
        target={'source_task_id':str(source_task_id),'account_email':_email(account_email),
                'team_id':_id(team_id),'sequence_id':_id(sequence_id),'contact_id':_id(contact_id),
                'contact_email':_email(contact_email),'reason':reason}
        fingerprint=hashlib.sha256(json.dumps(target,sort_keys=True,separators=(',',':')).encode()).hexdigest()
        with connect(self.database_url) as conn:
            conn.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,0))',('apollo-finish:'+request_key,))
            row=conn.execute('SELECT * FROM apollo_finish_intents WHERE request_key=%s',(request_key,)).fetchone()
            if row:
                if row['target_sha256']!=fingerprint:raise Conflict('Request key already binds another target')
                return self._summary(row)
            core=self.tasks.using(conn);core.get(source_task_id)
            task=core.create(actor,title='Reconcile Apollo sequence finish',
                description='Provider stop execution metadata; source task '+str(source_task_id)+
                    '. No sending authority; not a new approval.',approval_required=False)
            row=conn.execute('''INSERT INTO apollo_finish_intents
                (request_key,task_id,source_task_id,target,target_sha256,status)
                VALUES (%s,%s,%s,%s,%s,'prepared') RETURNING *''',
                (request_key,task['id'],source_task_id,Jsonb(target),fingerprint)).fetchone()
            core._event(conn,actor,'apollo_finish_prepared',None,'prepared',
                'Stop intent and Core work stored atomically',task=task,
                details={'request_key':request_key,'target_sha256':fingerprint})
            return self._summary(row)

    def get(self,actor,request_key):
        self.tasks._owner(actor);self._key(request_key)
        with connect(self.database_url) as conn:
            row=conn.execute('SELECT * FROM apollo_finish_intents WHERE request_key=%s',(request_key,)).fetchone()
            if not row:raise NotFound('Finish intent not found')
            return self._summary(row)

    def pending_for_account(self,actor,*,account_email,team_id):
        self.tasks._owner(actor);account_email=_email(account_email);team_id=_id(team_id)
        with connect(self.database_url) as conn:
            rows=conn.execute("SELECT * FROM apollo_finish_intents WHERE target->>'account_email'=%s AND target->>'team_id'=%s ORDER BY created_at DESC,request_key LIMIT 101",(account_email,team_id)).fetchall()
        return dict(items=[dict(**self._summary(r),contact_email=r['target']['contact_email']) for r in rows[:100]],has_more=len(rows)>100)

    def review_context(self,actor,request_key):
        """Owner-only local exact-target projection; never acquires credentials."""
        self.tasks._owner(actor);self._key(request_key)
        with connect(self.database_url) as conn:
            row=conn.execute('SELECT * FROM apollo_finish_intents WHERE request_key=%s',(request_key,)).fetchone()
            if not row:raise NotFound('Finish intent not found')
            expected=hashlib.sha256(json.dumps(row['target'],sort_keys=True,separators=(',',':')).encode()).hexdigest()
            if expected!=row['target_sha256']:raise Conflict('Finish target integrity mismatch')
            task=conn.execute('SELECT status FROM tasks WHERE id=%s',(row['task_id'],)).fetchone()
            observation=conn.execute('SELECT result,completed_at FROM apollo_finish_observations WHERE request_key=%s ORDER BY id DESC LIMIT 1',(request_key,)).fetchone()
            failure=conn.execute("SELECT details->>'code' AS code FROM audit_events WHERE kind='apollo_finish_not_dispatched' AND details->>'request_key'=%s ORDER BY id DESC LIMIT 1",(request_key,)).fetchone() if row['status']=='prepared' else None
            uncertain=conn.execute("SELECT details->>'uncertain_code' AS code FROM audit_events WHERE kind='apollo_finish_outcome' AND task_id=%s ORDER BY id DESC LIMIT 1",(row['task_id'],)).fetchone() if row['status']=='uncertain' else None
            return dict(**self._summary(row),target=row['target'],target_sha256=row['target_sha256'],
                not_dispatched_code=failure['code'] if failure else None,
                uncertain_code=uncertain['code'] if uncertain else None,
                can_request=row['status']=='prepared' and task['status'] not in ('cancelled','done'),
                observation=observation['result'] if observation else None,
                read_incomplete=bool(observation and observation['completed_at'] is None))

    def run_once(self,actor,request_key,*,expected_target_sha256=None):
        self.tasks._owner(actor);self._key(request_key)
        if not self.enabled or self.transport is None or self.transport.allow_requests is not True:
            raise Forbidden('Apollo finish execution is disabled')
        with connect(self.database_url) as conn:
            row=conn.execute('SELECT * FROM apollo_finish_intents WHERE request_key=%s FOR UPDATE',(request_key,)).fetchone()
            if not row:raise NotFound('Finish intent not found')
            if expected_target_sha256 is not None and row['target_sha256']!=expected_target_sha256:raise Conflict('Finish target changed; review again')
            if row['status']!='prepared':return self._summary(row)
            core=self.tasks.using(conn);task=core._task(conn,row['task_id'],lock=True)
            if task['status'] in ('cancelled','done'):
                raise Conflict('Terminal Core task cannot start a provider request')
            target=row['target']
            if hashlib.sha256(json.dumps(target,sort_keys=True,separators=(',',':')).encode()).hexdigest()!=row['target_sha256']:
                raise Conflict('Finish target integrity mismatch')
            if (self.transport.team_id!=target['team_id'] or
                    self.transport.expected_email!=target['account_email']):
                raise Forbidden('Transport account differs from prepared target')
            token=uuid4()
            conn.execute("UPDATE apollo_finish_intents SET status='attempting',attempt_token=%s,updated_at=clock_timestamp() WHERE request_key=%s",(token,request_key))
            self.tasks.using(conn)._event(conn,actor,'apollo_finish_claimed','prepared','attempting',
                'Single external attempt claimed before provider I/O',
                details={'request_key':request_key,'attempt_token':str(token)})
        # No database transaction or lock is held during external network I/O.
        try:
            receipt=self.transport.request_finish(sequence_id=target['sequence_id'],
                contact_id=target['contact_id'],expected_contact_email=target['contact_email'])
            accepted=(isinstance(receipt,FinishRequestReceipt) and receipt.outcome=='requested'
                      and receipt.sequence_id==target['sequence_id'] and receipt.contact_id==target['contact_id']
                      and type(receipt.job_id) is str and re.fullmatch(r'[0-9a-f]{24}',receipt.job_id)
                      and receipt.stop_confirmed is False and receipt.retry_allowed is False)
        except NotDispatched as exc:
            return self._release_not_dispatched(actor,request_key,token,exc.code)
        except Exception:
            # Even a raised local error after dispatch may hide an external effect.
            # Never leak provider details or silently retry an attempted command.
            receipt=None;accepted=False
        status='requested' if accepted else 'uncertain'
        with connect(self.database_url) as conn:
            row=conn.execute('SELECT * FROM apollo_finish_intents WHERE request_key=%s FOR UPDATE',(request_key,)).fetchone()
            if row['attempt_token']!=token or row['status'] not in ('attempting','uncertain'):
                raise Conflict('Finish attempt ownership changed')
            row=conn.execute('''UPDATE apollo_finish_intents SET status=%s,job_id=%s,
                updated_at=clock_timestamp() WHERE request_key=%s RETURNING *''',
                (status,receipt.job_id if accepted else None,request_key)).fetchone()
            core=self.tasks.using(conn);task=core._task(conn,row['task_id'],lock=True)
            if task['status'] not in ('cancelled','done'):
                reason=getattr(receipt,'reason',None) if status=='uncertain' else None
                core._change(conn,task,actor,'apollo_finish_outcome',
                    'Provider acknowledgement requires separate authoritative readback',
                    status='waiting',result=Jsonb(self._summary(row)),
                    event_details={'uncertain_code':reason if reason in UNCERTAIN_CODES else None})
            else:
                core._event(conn,actor,'apollo_finish_late_outcome',task['status'],task['status'],
                    'Late provider outcome recorded without reopening terminal task',task=task,
                    details={'request_key':request_key,'outcome':status})
            return self._summary(row)

    def _release_not_dispatched(self,actor,request_key,token,code):
        """Proven no POST: back to prepared, so only a new owner click can try again."""
        with connect(self.database_url) as conn:
            row=conn.execute('SELECT * FROM apollo_finish_intents WHERE request_key=%s FOR UPDATE',(request_key,)).fetchone()
            if row['attempt_token']!=token or row['status']!='attempting':return self._summary(row)
            row=conn.execute("UPDATE apollo_finish_intents SET status='prepared',attempt_token=NULL,updated_at=clock_timestamp() WHERE request_key=%s RETURNING *",(request_key,)).fetchone()
            self.tasks.using(conn)._event(conn,actor,'apollo_finish_not_dispatched','attempting','prepared',
                'Failed before the provider request was sent; no automatic retry',
                details={'request_key':request_key,'code':code})
            return dict(self._summary(row),not_dispatched_code=code)

    def hold_interrupted(self,actor,request_key):
        """Owner marks an interrupted attempt for reconciliation, never requeues.

        A late matching acknowledgement may still record requested; neither is a
        confirmed stop. This method must never be treated as proof of cancellation.
        """
        self.tasks._owner(actor);self._key(request_key)
        with connect(self.database_url) as conn:
            row=conn.execute('SELECT * FROM apollo_finish_intents WHERE request_key=%s FOR UPDATE',(request_key,)).fetchone()
            if not row:raise NotFound('Finish intent not found')
            if row['status']=='attempting':
                row=conn.execute("UPDATE apollo_finish_intents SET status='uncertain',updated_at=clock_timestamp() WHERE request_key=%s RETURNING *",(request_key,)).fetchone()
                self.tasks.using(conn)._event(conn,actor,'apollo_finish_interrupted','attempting','uncertain',
                    'Interrupted command held; external result must be reconciled',details={'request_key':request_key})
            return self._summary(row)

    def observe_once(self,actor,request_key,*,reader,expected_target_sha256=None):
        """Store one scoped readback, without resubmission or Core task completion.

        Production wiring must supply the fixed-host, identity-verifying adapter.
        Injected readers are trusted dependencies, not authenticated by this service.
        A crash leaves an incomplete read visible; no background retry is started.
        """
        self.tasks._owner(actor);self._key(request_key)
        if reader is None or getattr(reader,'allow_reads',None) is not True:
            raise Forbidden('Apollo readback is disabled')
        with connect(self.database_url) as conn:
            row=conn.execute('SELECT * FROM apollo_finish_intents WHERE request_key=%s FOR UPDATE',(request_key,)).fetchone()
            if not row:raise NotFound('Finish intent not found')
            if row['status']=='prepared':raise Conflict('No finish attempt to reconcile')
            if expected_target_sha256 is not None and row['target_sha256']!=expected_target_sha256:raise Conflict('Finish target changed; review again')
            target=row['target']
            if hashlib.sha256(json.dumps(target,sort_keys=True,separators=(',',':')).encode()).hexdigest()!=row['target_sha256']:
                raise Conflict('Finish target integrity mismatch')
            if (getattr(reader,'team_id',None)!=target['team_id'] or
                    getattr(reader,'expected_email',None)!=target['account_email']):
                raise Forbidden('Readback account differs from prepared target')
            observation=conn.execute('INSERT INTO apollo_finish_observations(request_key) VALUES (%s) RETURNING id',(request_key,)).fetchone()['id']
            self.tasks.using(conn)._event(conn,actor,'apollo_finish_read_started',None,'reading',
                'Scoped provider readback started',details={'request_key':request_key,'observation_id':observation})
        # Claim is durable before I/O. Network execution holds no database locks.
        result={'status':'unknown','reason':'readback_failed','observed_state':None}
        try:
            value=reader.observe(contact_id=target['contact_id'],contact_email=target['contact_email'],sequence_id=target['sequence_id'])
            from ..integrations import apollo_stop_observation as decoder
            reasons={getattr(decoder,name) for name in dir(decoder) if name.startswith('REASON_')}
            if type(value) is dict:
                status=value.get('status');state=value.get('observed_state');reason=value.get('reason')
                valid=((status=='finished_observed' and state=='finished' and reason==decoder.REASON_FINISHED_OBSERVED)
                    or (status=='not_finished_observed' and ((state=='active' and reason==decoder.REASON_NOT_FINISHED_ACTIVE)
                        or (state=='paused' and reason==decoder.REASON_NOT_FINISHED_PAUSED)))
                    or (status in ('unknown','ambiguous') and state is None and type(reason) is str and reason in reasons))
                if valid and ((status in ('unknown','ambiguous') and value.get('contact_id') is None and value.get('sequence_id') is None)
                    or (value.get('contact_id')==target['contact_id'] and value.get('sequence_id')==target['sequence_id'])):
                    result={'status':status,'reason':reason,'observed_state':state}
        except Exception:
            pass  # Persist only safe codes; provider payloads and exception text never enter audit.
        with connect(self.database_url) as conn:
            conn.execute('UPDATE apollo_finish_observations SET result=%s,completed_at=clock_timestamp() WHERE id=%s',(Jsonb(result),observation))
            core=self.tasks.using(conn);task=core._task(conn,row['task_id'],lock=True)
            core._event(conn,actor,'apollo_finish_read_observed',task['status'],task['status'],
                'Scoped observation recorded; no global stop or task completion inferred',task=task,
                details={'request_key':request_key,'observation_id':observation,**result})
        return self.latest_observation(actor,request_key)

    def latest_observation(self,actor,request_key):
        """Newest started read wins, even when an older read completes later."""
        self.tasks._owner(actor);self._key(request_key)
        with connect(self.database_url) as conn:
            if not conn.execute('SELECT 1 FROM apollo_finish_intents WHERE request_key=%s',(request_key,)).fetchone():
                raise NotFound('Finish intent not found')
            row=conn.execute('SELECT * FROM apollo_finish_observations WHERE request_key=%s ORDER BY id DESC LIMIT 1',(request_key,)).fetchone()
            return {'request_key':request_key,'observation_id':row['id'] if row else None,
                'observation':row['result'] if row else None,
                'read_incomplete':bool(row and row['completed_at'] is None),
                'stop_confirmed':False,'retry_allowed':False}
