"""Actual review -> observed provider identity -> passive recipient proposal.

No synthetic entity IDs, identity guesses, source authentication or provider calls.
Passive routing never changes state. Explicit owner takeover reuses human_owned
and does not classify email intent or confirm provider stop. Evidence acquisition is trusted
fixed-host runtime/owner diagnostic wiring; arbitrary supplied dicts are not
cryptographically authenticated by this component.
"""
import re
from hashlib import sha256
from psycopg.types.json import Jsonb
from ..core import Conflict,Forbidden,InvalidInput,NotFound,task_uuid
from ..db import connect
from ..integrations.apollo_sequence_stop import _id,_email
from ..integrations.apollo_sent_identity import SentIdentityExpectation,observe_sent_identity
from ..integrations.inbound_parser import parse_inbound_email,InboundParseError
from ..integrations.reply_routing import propose_reply_route
from .apollo_recipient_policy import ApolloRecipientPolicy
from .service import digest


class ApolloReviewIdentityStore:
    def __init__(self,tasks,*,expected_email,team_id,attio_workspace_id):
        self.tasks=tasks;self.mailbox=_email(expected_email);self.team_id=_id(team_id)
        self.policy=ApolloRecipientPolicy(tasks,workspace_id=attio_workspace_id)

    def record(self,actor,review_id,*,expected_digest,proof_kind,profile,apollo_message,
               gmail_mailbox,gmail_message_id,gmail_thread_id,raw_message):
        self.tasks._owner(actor);review_id=task_uuid(review_id)
        if proof_kind not in ('fixed_host_read','owner_diagnostic'):raise InvalidInput('Explicit identity provenance required')
        with connect(self.tasks.database_url) as conn:
            review=conn.execute('SELECT * FROM apollo_draft_reviews WHERE id=%s FOR UPDATE',(review_id,)).fetchone()
            if not review:raise NotFound('Review not found')
            if review['digest']!=expected_digest or digest(review['snapshot'])!=expected_digest:raise Conflict('Exact review differs')
            exp=review['snapshot']['expectation']
            if exp['sender']!=self.mailbox:raise Forbidden('Review mailbox mismatch')
            attempt=conn.execute('SELECT * FROM apollo_send_attempts WHERE review_id=%s',(review_id,)).fetchone()
            if (not attempt or attempt['status']!='completed' or attempt['review_digest']!=expected_digest
                or attempt['apollo_message_id']!=review['snapshot']['apollo_message_id']):
                raise Forbidden('Completed reviewed send required')
            expected=SentIdentityExpectation(team_id=self.team_id,user_id=exp['user_id'],email_account_id=exp['email_account_id'],contact_id=exp['contact_id'],apollo_message_id=review['snapshot']['apollo_message_id'],sender=self.mailbox,recipient=exp['recipient'])
            observed=observe_sent_identity(expected=expected,profile=profile,apollo_message=apollo_message,gmail_mailbox=gmail_mailbox,gmail_message_id=gmail_message_id,gmail_thread_id=gmail_thread_id,raw_message=raw_message)
            if observed['status']!='identity_observed':raise InvalidInput('Cross-provider evidence held')
            conn.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,0))',('apollo-review-identities',))
            previous=conn.execute('SELECT * FROM apollo_review_identities WHERE review_id=%s',(review_id,)).fetchone()
            if previous:
                if (previous['review_digest']!=expected_digest or previous['mailbox_id']!=self.mailbox
                    or previous['gmail_message_id']!=gmail_message_id or previous['evidence']!=observed or previous['proof_kind']!=proof_kind
                    or previous['evidence_sha256']!=digest(observed)):raise Conflict('Immutable review identity differs')
                return observed
            collision=conn.execute('SELECT 1 FROM apollo_review_identities WHERE mailbox_id=%s AND gmail_message_id=%s',(self.mailbox,gmail_message_id)).fetchone()
            if collision:raise Conflict('Gmail identity already bound')
            conn.execute('INSERT INTO apollo_review_identities(review_id,review_digest,mailbox_id,gmail_message_id,apollo_message_id,evidence,evidence_sha256,proof_kind) VALUES(%s,%s,%s,%s,%s,%s,%s,%s)',(review_id,expected_digest,self.mailbox,gmail_message_id,expected.apollo_message_id,Jsonb(observed),digest(observed),proof_kind))
            self.tasks.using(conn)._event(conn,actor,'apollo_review_identity_observed',None,'observed','Observed provider IDs attached to exact review; not reply authentication or stop authority',details={'review_id':str(review_id),'review_digest':expected_digest,'raw_sha256':observed['raw_sha256'],'proof_kind':proof_kind})
            return observed

    @staticmethod
    def _held(reason,matched=()):
        return dict(status='held',reason=reason,candidates=[],warnings=[],matched_review_ids=list(matched))

    def route_reply(self,actor,*,event_key):
        self.tasks._owner(actor)
        if type(event_key) is not str or not re.fullmatch(r'gmail-inbound:[0-9a-f]{64}',event_key):raise InvalidInput('Invalid inbound event')
        with connect(self.tasks.database_url) as conn:
            conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
            return self._route_reply(conn,actor,event_key=event_key)

    def _route_reply(self,conn,actor,*,event_key):
        self.tasks._owner(actor)
        if type(event_key) is not str or not re.fullmatch(r'gmail-inbound:[0-9a-f]{64}',event_key):raise InvalidInput('Invalid inbound event')
        inbound=conn.execute('SELECT * FROM inbound_messages WHERE event_key=%s',(event_key,)).fetchone()
        if not inbound:raise NotFound('Staged reply not found')
        if _email(inbound['mailbox_id'])!=self.mailbox:raise Forbidden('Inbound mailbox mismatch')
        route=None;person_key=None
        if conn.execute('SELECT 1 FROM inbound_content_conflicts WHERE event_key=%s',(event_key,)).fetchone():
            route=self._held('unresolved_provider_content_conflict')
        elif sha256(bytes(inbound['raw_message'])).hexdigest()!=inbound['raw_sha256']:
            route=self._held('inbound_integrity_mismatch')
        elif inbound['preparation_status']=='parse_rejected':route=self._held('stored_parse_rejection')
        else:
            try:parsed=parse_inbound_email(bytes(inbound['raw_message']))
            except InboundParseError:parsed=None
            if parsed is None or parsed.warnings:route=self._held('inbound_parser_defects_held')
        if route is None:
            rows=conn.execute("""SELECT i.*,r.snapshot,r.source_task_id FROM apollo_review_identities i JOIN apollo_draft_reviews r ON r.id=i.review_id WHERE i.mailbox_id=%s AND ((i.evidence->>'gmail_thread_id')=%s OR (i.evidence->>'rfc_message_id')=ANY(%s)) ORDER BY i.review_id LIMIT 1001""",(self.mailbox,inbound['thread_id'],list(set(parsed.in_reply_to+parsed.references)))).fetchall()
            if len(rows)>1000:route=self._held('identity_index_limit')
            index=[];person_keys={};matching=[]
            for row in rows if route is None else ():
                evidence=row['evidence']
                if (digest(evidence)!=row['evidence_sha256'] or digest(row['snapshot'])!=row['review_digest']
                    or evidence.get('apollo_message_id')!=row['apollo_message_id']
                    or evidence.get('gmail_message_id')!=row['gmail_message_id']
                    or row['snapshot']['expectation']['sender']!=self.mailbox
                    or row['snapshot']['apollo_message_id']!=row['apollo_message_id']):
                    route=self._held('identity_ledger_integrity_mismatch');break
                matched=((inbound['thread_id'] is not None and inbound['thread_id']==evidence['gmail_thread_id'])
                         or evidence['rfc_message_id'] in parsed.in_reply_to or evidence['rfc_message_id'] in parsed.references)
                if not matched:continue
                matching.append(str(row['review_id']))
                binding=conn.execute('SELECT * FROM apollo_review_recipients WHERE review_id=%s',(row['review_id'],)).fetchone()
                if not binding or binding['review_digest']!=row['review_digest']:
                    route=self._held('verified_recipient_context_missing',matching);break
                person=conn.execute('SELECT * FROM apollo_recipient_controls WHERE person_sync_key=%s',(binding['person_sync_key'],)).fetchone()
                company=conn.execute('SELECT * FROM apollo_company_controls WHERE company_sync_key=%s',(person['company_sync_key'],)).fetchone() if person else None
                if (not person or not company or str(person['workspace_id'])!=self.policy.workspace_id
                    or str(company['workspace_id'])!=self.policy.workspace_id):
                    route=self._held('recipient_context_mismatch',matching);break
                try:
                    company_id,person_id=self.policy._identities(conn,person['company_sync_key'],person['person_sync_key'])
                except (Forbidden,InvalidInput):
                    route=self._held('recipient_context_mismatch',matching);break
                if (str(company['company_record_id'])!=company_id['receipt']['record_id']
                    or str(person['person_record_id'])!=person_id['receipt']['record_id']
                    or person_id['source_task_id']!=row['source_task_id']
                    or person['recipient']!=row['snapshot']['expectation']['recipient']):
                    route=self._held('recipient_context_mismatch',matching);break
                # Generic routing IDs are explicitly namespaced as Apollo review
                # and Attio records. Never pass these into synthetic BD writers.
                index.append(dict(mailbox_id=self.mailbox,company_id=str(company['company_record_id']),contact_id=str(person['person_record_id']),message_id=str(row['review_id']),message_version=1,recipient=person['recipient'],provider_thread_id=evidence['gmail_thread_id'],rfc_message_id=evidence['rfc_message_id']))
                person_keys[str(row['review_id'])]=person['person_sync_key']
            if route is None:
                route=propose_reply_route(bytes(inbound['raw_message']),mailbox_id=self.mailbox,provider_thread_id=inbound['thread_id'],outbound_index=index)
                if route['status']=='candidate' and len(route['candidates'])==1:
                    person_key=person_keys[route['candidates'][0]['message_id']]
        return dict(event_key=event_key,raw_sha256=inbound['raw_sha256'],task_id=str(inbound['task_id']),route=route,
            routing_namespace='apollo_review_attio',person_sync_key=person_key,
            business_processed=False,stop_requested=False,sender_authenticated=False)


    def preview_takeover(self,actor,*,event_key):
        self.tasks._owner(actor)
        with connect(self.tasks.database_url) as conn:
            conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
            proposal=self._route_reply(conn,actor,event_key=event_key)
            inbound=conn.execute('SELECT raw_message FROM inbound_messages WHERE event_key=%s',(event_key,)).fetchone()
            try:
                parsed=parse_inbound_email(bytes(inbound['raw_message']))
                message=dict(sender=', '.join(a.address for a in parsed.from_addresses),subject=parsed.subject,body=parsed.text_body if parsed.text_body is not None else (parsed.html_body or ''))
            except InboundParseError:message=None
            recorded=conn.execute("SELECT 1 FROM audit_events WHERE kind='apollo_reply_human_takeover' AND details->>'event_key'=%s AND details->>'workspace_id'=%s",(event_key,self.policy.workspace_id)).fetchone() is not None
            local=conn.execute('SELECT state FROM apollo_recipient_controls WHERE person_sync_key=%s',(proposal['person_sync_key'],)).fetchone() if proposal['person_sync_key'] else None
            return dict(proposal=proposal,fingerprint=digest(proposal),message=message,decision_recorded=recorded,local_state=local['state'] if local else None,
                available=not recorded and proposal['route']['status']=='candidate' and proposal['person_sync_key'] is not None)

    def reply_inbox(self,actor):
        self.tasks._owner(actor)
        with connect(self.tasks.database_url) as conn:
            rows=conn.execute('SELECT event_key,recorded_at FROM inbound_messages WHERE mailbox_id=%s ORDER BY recorded_at DESC,event_key LIMIT 101',(self.mailbox,)).fetchall()
        return dict(items=[dict(event_key=r['event_key'],recorded_at=r['recorded_at'].isoformat()) for r in rows[:100]],has_more=len(rows)>100)

    def take_over_reply(self,actor,*,event_key,expected_fingerprint,reason):
        """Explicit owner's existing human_owned command, never email-intent inference.

        Locks serialize inbound conflict insertion, identity registration and
        recipient mutations; the audit receipt and state change commit together.
        This does not finish any provider sequence or recall queued emails.
        """
        self.tasks._owner(actor)
        if type(event_key) is not str or not re.fullmatch(r'gmail-inbound:[0-9a-f]{64}',event_key):raise InvalidInput('Invalid inbound event')
        if type(expected_fingerprint) is not str or not re.fullmatch(r'[0-9a-f]{64}',expected_fingerprint):raise InvalidInput('Invalid reply fingerprint')
        reason=self.policy._reason(reason)
        with connect(self.tasks.database_url) as conn:
            inbound=conn.execute('SELECT mailbox_id FROM inbound_messages WHERE event_key=%s',(event_key,)).fetchone()
            if not inbound:raise NotFound('Staged reply not found')
            if _email(inbound['mailbox_id'])!=self.mailbox:raise Forbidden('Inbound mailbox mismatch')
            conn.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,0))',('inbound:gmail:'+inbound['mailbox_id'],))
            conn.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,0))',('apollo-review-identities',))
            previous=conn.execute("SELECT details FROM audit_events WHERE kind='apollo_reply_human_takeover' AND details->>'event_key'=%s ORDER BY id LIMIT 1",(event_key,)).fetchone()
            if previous:
                if (previous['details'].get('route_fingerprint')!=expected_fingerprint
                    or previous['details'].get('workspace_id')!=self.policy.workspace_id):raise Conflict('Reply decision already binds different evidence')
                return dict(recorded=True,already_recorded=True,state_at_decision='human_owned',provider_stop_confirmed=False)
            proposal=self._route_reply(conn,actor,event_key=event_key)
            if digest(proposal)!=expected_fingerprint:raise Conflict('Reply evidence changed; review again')
            if proposal['route']['status']!='candidate' or proposal['person_sync_key'] is None:raise Forbidden('Verified unique recipient context required')
            self.policy._set_state_in_transaction(conn,actor,proposal['person_sync_key'],state='human_owned',reason=reason)
            self.tasks.using(conn)._event(conn,actor,'apollo_reply_human_takeover',None,'human_owned',reason,
                details=dict(event_key=event_key,route_fingerprint=expected_fingerprint,workspace_id=self.policy.workspace_id,
                    person_sync_key=proposal['person_sync_key'],review_id=proposal['route']['candidates'][0]['message_id'],raw_sha256=proposal['raw_sha256']))
            return dict(recorded=True,already_recorded=False,state_at_decision='human_owned',provider_stop_confirmed=False)
