"""Project existing Core agent results into owner qualification review.

No agent registration, research, network, auto-activation or send. Core owns its
approval; qualification/provenance and that approval commit in one transaction.
"""
import json
from ..core import Conflict,Forbidden,InvalidInput,NotFound,task_uuid,utc_datetime
from ..db import connect
from .service import CHECKS,digest
from .apollo_recipient_policy import ApolloRecipientPolicy


def validate_assessment(review,result,evidence):
    """Shared result/evidence validation; task/receipt checks stay in _load."""
    if (type(result) is not dict or result.get('synthetic') is True
        or type(evidence) is not list or not 1<=len(evidence)<=100):
        raise InvalidInput('Bounded real assessment evidence required')
    # Evidence is displayed as escaped text, never fetched or treated as instructions.
    if len(json.dumps({'result':result,'evidence':evidence}).encode('utf-8'))>131072:
        raise InvalidInput('Assessment too large')
    references={}
    for item in evidence:
        if (type(item) is not dict or item.get('synthetic') is True
            or type(item.get('reference')) is not str or not 1<=len(item['reference'])<=2000
            or type(item.get('note')) is not str or len(item['note'])>4000
            or not utc_datetime(item.get('captured_at'))):raise InvalidInput('Assessment evidence invalid')
        if item['reference'] in references:raise InvalidInput('Ambiguous evidence reference')
        references[item['reference']]=item
    proposal=result.get('recipient_eligibility')
    if type(proposal) is not dict or set(proposal)!={'schema_version','review_id','review_digest','person_sync_key','checks','sources','valid_until'}:
        raise InvalidInput('Unsupported recipient assessment')
    if (proposal['schema_version']!='apollo-qualification-1' or proposal['review_id']!=str(review['id'])
        or proposal['review_digest']!=review['digest'] or digest(review['snapshot'])!=review['digest']):
        raise Conflict('Assessment review version differs')
    checks=proposal['checks'];sources=proposal['sources']
    if (type(checks) is not dict or set(checks)!=CHECKS or any(v is not None and type(v) is not bool for v in checks.values())
        or type(sources) is not dict or set(sources)!=CHECKS):raise InvalidInput('Exact assessment checks required')
    for key in CHECKS:
        refs=sources[key]
        if (type(refs) is not list or len(refs)>10 or (checks[key] is not None and not refs)
            or any(type(r) is not str or r not in references for r in refs)):
            raise InvalidInput('Assessment check lacks captured source')
    expiry=utc_datetime(proposal['valid_until'])
    if expiry is None:raise InvalidInput('Assessment expiry required')
    person_key=ApolloRecipientPolicy._key(proposal['person_sync_key'])
    return proposal,references,expiry,person_key


class ApolloQualificationReviews:
    def __init__(self,policy):
        if not isinstance(policy,ApolloRecipientPolicy):raise InvalidInput('Durable recipient policy required')
        self.policy=policy;self.tasks=policy.tasks

    def _load(self,conn,review,task_id,*,lock=False):
        task=self.tasks.using(conn)._task(conn,task_id,lock=lock)
        receipt=conn.execute('SELECT * FROM executions WHERE task_id=%s',(task['id'],)).fetchone()
        if (task['status']!='review' or task['approval']!='pending' or not receipt
            or receipt['status']!='succeeded' or receipt['agent_id']!=task['owner_agent_id']
            or receipt['result']!=task['result'] or receipt['evidence']!=task['evidence']):
            raise Forbidden('Successful pending Core assessment required')
        result=task['result'];evidence=task['evidence']
        proposal,references,expiry,person_key=validate_assessment(review,result,evidence)
        binding=conn.execute('SELECT * FROM apollo_review_recipients WHERE review_id=%s',(review['id'],)).fetchone()
        if not binding or binding['review_digest']!=review['digest'] or binding['person_sync_key']!=person_key:
            raise Forbidden('Assessment recipient binding differs')
        fresh=conn.execute('SELECT %s>clock_timestamp() AS fresh',(expiry,)).fetchone()['fresh']
        fingerprint=digest({'result':result,'evidence':evidence})
        return task,proposal,references,fingerprint,fresh

    def list_for_review(self,actor,review_id):
        self.tasks._owner(actor);review_id=task_uuid(review_id)
        with connect(self.tasks.database_url) as conn:
            review=conn.execute('SELECT * FROM apollo_draft_reviews WHERE id=%s',(review_id,)).fetchone()
            if not review:raise NotFound('Review not found')
            rows=conn.execute("SELECT id FROM tasks WHERE status='review' AND approval='pending' AND result->'recipient_eligibility'->>'review_id'=%s ORDER BY updated_at,id LIMIT 6",(str(review_id),)).fetchall()
            items=[]
            for row in rows[:5]:
                try:
                    task,p,refs,fp,fresh=self._load(conn,review,row['id'])
                    items.append(dict(task_id=str(task['id']),task_version=task['version'],fingerprint=fp,
                        checks=p['checks'],sources=p['sources'],evidence=list(refs.values()),valid_until=p['valid_until'],
                        acceptable=fresh and all(type(v) is bool for v in p['checks'].values()),held=False))
                except (Forbidden,InvalidInput,Conflict):
                    items.append(dict(task_id=str(row['id']),held=True,acceptable=False))
            return dict(items=items,has_more=len(rows)>5)

    def decide(self,actor,*,review_id,task_id,task_version,expected_digest,assessment_fingerprint,decision,reason):
        self.tasks._owner(actor);review_id=task_uuid(review_id);task_id=task_uuid(task_id)
        reason=self.policy._reason(reason)
        if type(task_version) is not int or task_version<1:raise InvalidInput('Assessment version required')
        if decision not in ('accept','reject'):raise InvalidInput('Invalid qualification decision')
        with connect(self.tasks.database_url) as conn:
            # Same ordering as executor: review before source task/control locks.
            review=conn.execute('SELECT * FROM apollo_draft_reviews WHERE id=%s FOR UPDATE',(review_id,)).fetchone()
            if not review:raise NotFound('Review not found')
            if review['digest']!=expected_digest:raise Conflict('Stale review')
            task,p,refs,fp,fresh=self._load(conn,review,task_id,lock=True)
            if task['version']!=task_version or fp!=assessment_fingerprint:raise Conflict('Stale assessment')
            if decision=='accept' and (not fresh or any(type(v) is not bool for v in p['checks'].values())):
                raise Forbidden('Unknown or expired assessment cannot qualify')
            core=self.tasks.using(conn)
            core.approve(actor,task_id,version=task_version,reason=reason,reject=decision=='reject')
            if decision=='accept':
                self.policy._qualify_in_transaction(conn,actor,p['person_sync_key'],checks=p['checks'],valid_until=p['valid_until'],reason=reason,qualification_task_id=task_id,qualification_fingerprint=fp)
            return dict(recorded=True,decision=decision,send_authorized=False)
