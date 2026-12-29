"""Windows DPAPI -> fixed-host Apollo transport -> durable executor wiring.
No credentials in arguments, responses or review snapshots. No startup sends.
"""
import json
import hashlib
from ..core import Forbidden,Conflict,InvalidInput,NotFound
from ..integrations.apollo_setup import APOLLO_KEY_PATH
from ..integrations.windows_token import _transform
from ..integrations.apollo_sequence_stop import _id,_email
from ..integrations.apollo_draft_check import DraftExpectation
from ..integrations.apollo_mail_transport import ApolloMailTransport
from .apollo_draft_reviews import ApolloDraftReviews
from .apollo_send_attempts import ApolloSendAttempts


_IDENTITY_STAGES={'apollo_profile_unverified','apollo_search_unverified','sent_identity_unconfirmed',
    'provider_identity_missing','gmail_identity_unverified','gmail_raw_unverified','identity_evidence_held'}


def load_saved_key(expected_email):
    try:
        if APOLLO_KEY_PATH.stat().st_size>65536:raise ValueError()
        value=json.loads(_transform(APOLLO_KEY_PATH.read_bytes(),decrypt=True))
        if (type(value) is not dict or value.get('provider')!='apollo'
                or value.get('expected_email')!=expected_email or type(value.get('key')) is not str):raise ValueError()
        return value['key']
    except (OSError,ValueError,UnicodeError):
        raise Forbidden('Saved Apollo credential unavailable') from None


class ApolloRuntime:
    def __init__(self,tasks,*,expected_email,team_id,send_policy=None,attio_workspace_id=None,
                 attio_workspace_slug=None,user_id=None,email_account_id=None,attio_object_ids=None):
        self.tasks=tasks;self.expected_email=_email(expected_email);self.team_id=_id(team_id)
        if (user_id is None)!=(email_account_id is None):raise Forbidden('Draft intake requires user and mailbox')
        self.user_id=None if user_id is None else _id(user_id)
        self.email_account_id=None if email_account_id is None else _id(email_account_id)
        if send_policy is not None and not callable(send_policy):raise Forbidden('Invalid campaign policy checker')
        if attio_workspace_id is not None:
            if send_policy is not None:raise Forbidden('Choose one campaign policy integration')
            from .apollo_recipient_policy import ApolloRecipientPolicy
            send_policy=ApolloRecipientPolicy(tasks,workspace_id=attio_workspace_id)
        self.send_policy=send_policy
        if attio_workspace_slug is not None:
            from ..integrations.attio_records import _text
            from .apollo_recipient_policy import ApolloRecipientPolicy
            _text(attio_workspace_slug,200)
            if not isinstance(send_policy,ApolloRecipientPolicy):raise Forbidden('CRM history requires recipient integration')
        self.attio_workspace_slug=attio_workspace_slug
        if attio_object_ids is not None and attio_workspace_slug is None:raise Forbidden('Recipient onboarding requires CRM workspace')
        self.attio_object_ids=attio_object_ids

    def qualification_reviews(self):
        from .apollo_recipient_policy import ApolloRecipientPolicy
        from .apollo_qualification_reviews import ApolloQualificationReviews
        if not isinstance(self.send_policy,ApolloRecipientPolicy):raise Forbidden('Qualification integration unavailable')
        return ApolloQualificationReviews(self.send_policy)

    def identity_store(self):
        from .apollo_recipient_policy import ApolloRecipientPolicy
        from .apollo_review_identity import ApolloReviewIdentityStore
        if not isinstance(self.send_policy,ApolloRecipientPolicy):raise Forbidden('Recipient identity integration unavailable')
        return ApolloReviewIdentityStore(self.tasks,expected_email=self.expected_email,
            team_id=self.team_id,attio_workspace_id=self.send_policy.workspace_id)

    def route_reply(self,actor,*,event_key):
        self.tasks._owner(actor)
        # Read-only local evidence. No credential loading, HTTP or stop authority.
        return self.identity_store().route_reply(actor,event_key=event_key)

    def reply_inbox(self,actor):
        self.tasks._owner(actor)
        return self.identity_store().reply_inbox(actor)

    def _acquire_missing_identities(self,actor,*,limit=10):
        """Apollo returns provider IDs minutes after completion; re-read them here.

        Read-only, newest completed reviews of this mailbox. A hold keeps the
        send unchanged and is simply tried again on the next owner read.
        """
        from ..db import connect
        with connect(self.tasks.database_url) as conn:
            conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
            rows=conn.execute("""SELECT r.id,r.digest FROM apollo_send_attempts a
                JOIN apollo_draft_reviews r ON r.id=a.review_id
                LEFT JOIN apollo_review_identities i ON i.review_id=a.review_id
                WHERE a.status='completed' AND i.review_id IS NULL
                AND r.snapshot->'expectation'->>'sender'=%s
                ORDER BY a.updated_at DESC,r.id LIMIT %s""",(self.expected_email,limit)).fetchall()
        acquired,held=0,[]
        for row in rows:
            try:
                self.observe_identity(actor,str(row['id']),expected_digest=row['digest'])
                acquired+=1
            except Exception as error:
                from ..integrations.apollo_sequence_stop import ApolloStopError
                held.append(error.code if isinstance(error,ApolloStopError) and error.code in _IDENTITY_STAGES else 'identity_unconfirmed')
        return dict(identities_acquired=acquired,identities_held=held)

    def read_known_threads(self,actor,*,max_threads=50,max_messages=20):
        """Owner-triggered read of replies in threads of persisted sent identities.

        persisted identity → strict Gmail profile → threads.get(minimal) →
        bounded messages.get RAW → existing InboundStore. Never a mailbox scan,
        classification, routing decision, send or stop. No DB locks across HTTP.
        """
        from ..db import connect
        from .service import digest
        from .inbound_store import InboundStore
        from ..integrations.gmail_event_plan import build_event_key
        self.tasks._owner(actor)
        store=self.identity_store()
        identities=self._acquire_missing_identities(actor)
        with connect(self.tasks.database_url) as conn:
            conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
            rows=conn.execute('SELECT * FROM apollo_review_identities WHERE mailbox_id=%s ORDER BY recorded_at DESC,review_id LIMIT %s',
                (store.mailbox,max_threads+1)).fetchall()
            known={}
            for row in rows[:max_threads]:
                evidence=row['evidence']
                if (digest(evidence)!=row['evidence_sha256'] or evidence.get('gmail_message_id')!=row['gmail_message_id']
                        or type(evidence.get('gmail_thread_id')) is not str):
                    raise Conflict('Identity ledger integrity mismatch')
                known.setdefault(evidence['gmail_thread_id'],set()).add(row['gmail_message_id'])
            staged={r['provider_message_id'] for r in conn.execute(
                'SELECT provider_message_id FROM inbound_messages WHERE mailbox_id=%s AND thread_id=ANY(%s)',
                (store.mailbox,list(known))).fetchall()}
        result=dict(threads_checked=0,fetched=0,inserted=0,duplicates=0,held=0,thread_errors=[],
            more_threads=len(rows)>max_threads,more_messages=False,classified=False,sent=False,**identities)
        if not known:return result
        from ..integrations.gmail_oauth import load_gmail_credentials
        from ..integrations.gmail_reader import GmailReader,GmailReadError
        credentials=load_gmail_credentials(expected_email=self.expected_email)
        reader=GmailReader(credentials.token,expected_email=self.expected_email,query='in:anywhere')
        if reader.verify_mailbox_exact()!=store.mailbox:raise Forbidden('Gmail mailbox differs from runtime')
        wanted=[]
        for thread_id,sent_ids in sorted(known.items()):
            try:items=reader.get_thread_minimal(thread_id=thread_id)
            except GmailReadError as error:
                result['thread_errors'].append(error.code);continue
            result['threads_checked']+=1
            for item in items:
                # Own outgoing messages (sent identity, SENT/DRAFT labels) are not replies.
                if item['id'] in sent_ids or item['id'] in staged or {'SENT','DRAFT'} & set(item['labels']):continue
                if len(wanted)>=max_messages:result['more_messages']=True;break
                wanted.append((thread_id,item['id']))
        responses=[]
        for thread_id,message_id in wanted:
            try:raw=reader.get_raw_message(message_id=message_id)
            except GmailReadError as error:
                result['thread_errors'].append(error.code);continue
            if raw.get('threadId')!=thread_id:
                result['thread_errors'].append('thread_identity_mismatch');continue
            responses.append(dict(id=raw['id'],threadId=raw['threadId'],raw=raw.get('raw')))
        result['fetched']=len(responses)
        if responses:
            receipt=InboundStore(self.tasks).ingest_gmail_batch(actor,mailbox_id=store.mailbox,responses=responses)
            result.update(inserted=len(receipt.inserted_keys)+len(receipt.rejected_keys),
                duplicates=len(receipt.duplicate_keys),held=len(receipt.held_keys)+len(receipt.conflict_fingerprints))
        result['event_keys']=[build_event_key(store.mailbox,r['id']) for r in responses]
        return result

    def reply_preview(self,actor,*,event_key):
        self.tasks._owner(actor)
        preview=self.identity_store().preview_takeover(actor,event_key=event_key)
        if preview['decision_recorded'] and self.attio_workspace_slug is not None:
            try:preview['crm_history']=self.reply_history_context(actor,event_key=event_key)
            except Exception:preview['crm_history']={'status':'unconfirmed','retry_allowed':False}
        return preview

    def take_over_reply(self,actor,*,event_key,expected_fingerprint,reason):
        self.tasks._owner(actor)
        result=self.identity_store().take_over_reply(actor,event_key=event_key,
            expected_fingerprint=expected_fingerprint,reason=reason)
        if self.attio_workspace_slug is not None:
            # The local control has already committed. A CRM outage must never
            # undo it or accidentally re-enable mail sending.
            try:
                from .attio_reply_history import AttioReplyHistory
                history=AttioReplyHistory(self.send_policy)
                context=history.context(actor,event_key=event_key)
                result['crm_history']=history.run_once(actor,event_key=event_key,
                    expected_target_sha256=context['target_sha256'],writer_factory=self._attio_history_writer)
            except Exception:result['crm_history']={'status':'unconfirmed','retry_allowed':False}
        return result

    def reply_history_context(self,actor,*,event_key):
        self.tasks._owner(actor)
        if self.attio_workspace_slug is None:raise Forbidden('CRM history is not configured')
        from .attio_reply_history import AttioReplyHistory
        return AttioReplyHistory(self.send_policy).context(actor,event_key=event_key)

    def _attio_token(self):
        from ..integrations.windows_token import TOKEN_PATH
        from ..integrations.attio_records import _unique_json_object
        try:
            if TOKEN_PATH.stat().st_size>65536:raise ValueError()
            saved=json.loads(_transform(TOKEN_PATH.read_bytes(),decrypt=True),object_pairs_hook=_unique_json_object)
            if (type(saved) is not dict or saved.get('workspace')!=self.attio_workspace_slug
                    or type(saved.get('token')) is not str):raise ValueError()
            return saved['token']
        except (OSError,ValueError,UnicodeError):raise Forbidden('Saved Attio credential unavailable') from None

    def _attio_history_writer(self,target):
        from ..integrations.attio_notes import AttioNotes
        if target['workspace_id']!=self.send_policy.workspace_id:raise Forbidden('CRM workspace differs')
        return AttioNotes(self._attio_token(),workspace_slug=self.attio_workspace_slug,
            workspace_id=target['workspace_id'],object_ids=target['object_ids'],allow_writes=True)

    def _onboarding(self):
        from ..integrations.attio_records import AttioRecords
        from .apollo_recipient_onboarding import ApolloRecipientOnboarding
        from .apollo_recipient_policy import ApolloRecipientPolicy
        if not isinstance(self.send_policy,ApolloRecipientPolicy) or self.attio_object_ids is None:
            raise Forbidden('Recipient onboarding integration unavailable')
        client=AttioRecords(self._attio_token(),workspace_slug=self.attio_workspace_slug,
            workspace_id=self.send_policy.workspace_id,object_ids=self.attio_object_ids,allow_writes=True)
        return ApolloRecipientOnboarding(self.send_policy,client=client,enabled=True)

    def onboarding_sources(self,actor):
        """Recorded company research a recipient can belong to. Local read only."""
        from .apollo_recipient_policy import ApolloRecipientPolicy
        from .sweep_lab import SweepLabResearch
        self.tasks._owner(actor)
        if not isinstance(self.send_policy,ApolloRecipientPolicy) or self.attio_object_ids is None:
            raise Forbidden('Recipient onboarding integration unavailable')
        return SweepLabResearch(self.tasks).recent(actor)

    def onboard_recipient(self,actor,*,source_task_id,email,first_name,last_name,reason):
        """Company comes from the research record. CRM create-or-link and paused controls only."""
        from .sweep_lab import SweepLabResearch
        self.tasks._owner(actor)
        try:research=SweepLabResearch(self.tasks).get(actor,source_task_id)
        except NotFound:raise Forbidden('Recorded research required') from None
        return self._onboarding().onboard(actor,source_task_id=research['task_id'],
            company=dict(domain=research['domain'],name=research['company']),
            person=dict(email=email,first_name=first_name,last_name=last_name,full_name=first_name+' '+last_name),
            reason=reason)

    def reconcile_recipient(self,actor,request_key):
        self.tasks._owner(actor)
        return self._onboarding().reconcile_read_only(actor,request_key)

    def reply_sequence_context(self,actor,*,event_key,expected_fingerprint):
        from ..db import connect
        from ..integrations.apollo_sequence_stop import ApolloSequenceStop
        self.tasks._owner(actor)
        store=self.identity_store();preview=store.preview_takeover(actor,event_key=event_key)
        proposal=preview['proposal']
        if preview['fingerprint']!=expected_fingerprint:raise Conflict('Reply context changed; review again')
        if (not preview['decision_recorded'] or proposal['route']['status']!='candidate'
            or proposal['person_sync_key'] is None):raise Forbidden('Explicit verified reply takeover required')
        with connect(self.tasks.database_url) as conn:
            receipt=conn.execute("SELECT details FROM audit_events WHERE kind='apollo_reply_human_takeover' AND details->>'event_key'=%s AND details->>'workspace_id'=%s",(event_key,store.policy.workspace_id)).fetchone()
            if not receipt or receipt['details'].get('route_fingerprint')!=expected_fingerprint:raise Conflict('Takeover evidence differs')
            _,person=store.policy._controls(conn,proposal['person_sync_key'])
            if person['state']!='human_owned':raise Forbidden('Conversation is no longer owned by human')
        review_id=proposal['route']['candidates'][0]['message_id']
        review=ApolloDraftReviews(self.tasks).get(actor,review_id)
        expected=review['snapshot']['expectation']
        if expected['sender']!=self.expected_email:raise Forbidden('Reply account differs from runtime')
        reader=ApolloSequenceStop(load_saved_key(self.expected_email),expected_account_email=self.expected_email,expected_team_id=self.team_id,allow_requests=False)
        profile=reader._request('GET','/api/v1/users/api_profile')
        if (profile.get('team_id')!=self.team_id or profile.get('id')!=expected['user_id']
            or _email(profile.get('email'))!=self.expected_email):raise Forbidden('Provider profile mismatch')
        contact=reader._request('GET','/api/v1/contacts/'+_id(expected['contact_id'])).get('contact')
        if (type(contact) is not dict or contact.get('id')!=expected['contact_id']
            or _email(contact.get('email'))!=expected['recipient']):raise Forbidden('Provider contact mismatch')
        members=contact.get('emailer_campaign_ids')
        if type(members) is not list or len(members)>1000:raise Forbidden('Sequence membership unknown')
        ids=[_id(v) for v in members]
        if len(set(ids))!=len(ids):raise Forbidden('Ambiguous sequence membership')
        return dict(event_key=event_key,reply_fingerprint=expected_fingerprint,source_task_id=proposal['task_id'],
            contact_id=expected['contact_id'],contact_email=expected['recipient'],sequence_ids=ids,stop_confirmed=False)

    def prepare_reply_finish(self,actor,*,event_key,expected_fingerprint,sequence_id,reason):
        from .apollo_finish_intents import ApolloFinishIntents
        self.tasks._owner(actor);sequence_id=_id(sequence_id)
        if type(reason) is not str or not reason.strip() or len(reason)>2000:raise InvalidInput('Bounded finish reason required')
        context=self.reply_sequence_context(actor,event_key=event_key,expected_fingerprint=expected_fingerprint)
        if sequence_id not in context['sequence_ids']:raise Forbidden('Selected sequence membership not verified')
        request_key='reply-finish:'+hashlib.sha256((event_key+':'+context['contact_id']+':'+sequence_id).encode()).hexdigest()
        return ApolloFinishIntents(self.tasks).prepare(actor,request_key=request_key,source_task_id=context['source_task_id'],
            account_email=self.expected_email,team_id=self.team_id,sequence_id=sequence_id,
            contact_id=context['contact_id'],contact_email=context['contact_email'],reason=reason)

    def finish_inbox(self,actor):
        from .apollo_finish_intents import ApolloFinishIntents
        return ApolloFinishIntents(self.tasks).pending_for_account(actor,account_email=self.expected_email,team_id=self.team_id)

    def finish_context(self,actor,request_key):
        from .apollo_finish_intents import ApolloFinishIntents
        self.tasks._owner(actor)
        context=ApolloFinishIntents(self.tasks).review_context(actor,request_key)
        target=context['target']
        if target['account_email']!=self.expected_email or target['team_id']!=self.team_id:
            raise Forbidden('Finish target account differs from runtime')
        return context

    def execute_finish(self,actor,request_key,*,expected_target_sha256,operation):
        from .apollo_finish_intents import ApolloFinishIntents
        from ..integrations.apollo_sequence_stop import ApolloSequenceStop
        from ..integrations.apollo_finish_readback import ApolloFinishReadback
        self.tasks._owner(actor)
        if operation not in ('finish_once','observe'):raise InvalidInput('Invalid finish operation')
        context=self.finish_context(actor,request_key)
        if context['target_sha256']!=expected_target_sha256:raise Conflict('Finish target changed; review again')
        # A terminal/replayed mutation needs no credential or provider access.
        if operation=='finish_once' and context['status']!='prepared':
            return {k:context[k] for k in ('request_key','status','stop_confirmed','retry_allowed')}
        if operation=='finish_once' and not context['can_request']:raise Conflict('Finish task is terminal')
        if operation=='observe' and context['status']=='prepared':raise Conflict('No finish attempt to observe')
        transport=ApolloSequenceStop(load_saved_key(self.expected_email),expected_account_email=self.expected_email,
            expected_team_id=self.team_id,allow_requests=operation=='finish_once')
        service=ApolloFinishIntents(self.tasks,transport=transport,enabled=operation=='finish_once')
        if operation=='finish_once':
            result=service.run_once(actor,request_key,expected_target_sha256=expected_target_sha256)
        else:
            reader=ApolloFinishReadback(transport._request,expected_account_email=self.expected_email,
                expected_team_id=self.team_id,allow_reads=True)
            result=service.observe_once(actor,request_key,reader=reader,expected_target_sha256=expected_target_sha256)
        return self._with_event_history(actor,result,request_key=request_key)

    def _with_event_history(self,actor,result,**source):
        # The send/finish state has already committed. CRM failures are reported
        # per event and never change it or trigger another provider request.
        if self.attio_workspace_slug is None:return result
        try:
            from .attio_event_history import AttioEventHistory
            history=AttioEventHistory(self.send_policy).record_all(actor,writer_factory=self._attio_history_writer,**source)
        except Exception:history=[{'status':'unconfirmed'}]
        return dict(result,crm_history=history)

    def _crm_ledgers(self):
        from .attio_event_history import AttioEventHistory,SEND_KINDS,FINISH_KINDS
        from .attio_reply_history import AttioReplyHistory
        return AttioReplyHistory(self.send_policy),AttioEventHistory(self.send_policy),list(SEND_KINDS+FINISH_KINDS)

    def crm_history_items(self,actor):
        """Local list of history notes not confirmed as created. No credentials or HTTP."""
        from ..db import connect
        self.tasks._owner(actor)
        if self.attio_workspace_slug is None:return dict(configured=False,items=[])
        reply,events,kinds=self._crm_ledgers()
        with connect(self.tasks.database_url) as conn:
            rows=conn.execute("""SELECT id,kind,details->>'event_key' AS event_key FROM audit_events
                WHERE kind='apollo_reply_human_takeover' OR kind=ANY(%s) ORDER BY id DESC LIMIT 200""",(kinds,)).fetchall()
        items=[]
        for row in rows:
            kind,source=('reply',row['event_key']) if row['kind']=='apollo_reply_human_takeover' else ('event',str(row['id']))
            try:
                context=(reply.context(actor,event_key=source) if kind=='reply'
                         else events.context(actor,source_event_id=row['id']))
            except (Forbidden,NotFound,InvalidInput):continue
            except Exception:
                items.append(dict(kind=kind,source=source,title='Historia Buhhu BD',status='unconfirmed',error_code=None,target_sha256=None,can_write=False))
                continue
            if context['status']=='created':continue
            items.append(dict(kind=kind,source=source,title=context['target']['title'],status=context['status'],error_code=context['error_code'],
                target_sha256=context['target_sha256'],can_write=context['status']=='not_recorded' or context['retry_allowed']))
        return dict(configured=True,items=items)

    def write_crm_history(self,actor,*,kind,source,expected_target_sha256):
        """Explicit owner action: first write or retry after proven non-dispatch only."""
        self.tasks._owner(actor)
        if self.attio_workspace_slug is None:raise Forbidden('CRM history is not configured')
        reply,events,_=self._crm_ledgers()
        if kind=='reply':
            return reply.run_once(actor,event_key=source,expected_target_sha256=expected_target_sha256,
                writer_factory=self._attio_history_writer,retry=True)
        if kind!='event' or not source.isdecimal() or len(source)>18:raise InvalidInput('Invalid CRM history source')
        return events.run_once(actor,source_event_id=int(source),expected_target_sha256=expected_target_sha256,
            writer_factory=self._attio_history_writer,retry=True)

    def event_history(self,actor,*,review_id=None,request_key=None):
        """Local CRM history status of send/finish events; no credentials or HTTP."""
        self.tasks._owner(actor)
        if self.attio_workspace_slug is None:raise Forbidden('CRM history is not configured')
        from .attio_event_history import AttioEventHistory
        history=AttioEventHistory(self.send_policy);items=[]
        for event_id in history.source_events(actor,review_id=review_id,request_key=request_key):
            try:context=history.context(actor,source_event_id=event_id)
            except (Forbidden,NotFound):continue
            except Exception:context={'status':'unconfirmed'}
            items.append(dict(source_event_id=event_id,status=context['status']))
        return items

    def recipient_status(self,actor,review_id):
        self.tasks._owner(actor)
        from .apollo_recipient_policy import ApolloRecipientPolicy
        if not isinstance(self.send_policy,ApolloRecipientPolicy):
            return dict(eligible=False,reason='integration_unavailable',send_authorized=False)
        return self.send_policy.inspect_review(actor,review_id)

    def open_cases(self,actor):
        """Local projection only. No credentials or HTTP."""
        from .apollo_open_cases import ApolloOpenCases
        from .apollo_recipient_policy import ApolloRecipientPolicy
        self.tasks._owner(actor)
        store=self.identity_store() if isinstance(self.send_policy,ApolloRecipientPolicy) else None
        return ApolloOpenCases(self.tasks,reply_store=store).open_cases(actor)

    def _outreach_policy(self):
        from .apollo_recipient_policy import ApolloRecipientPolicy
        if not isinstance(self.send_policy,ApolloRecipientPolicy) or self.user_id is None:
            raise Forbidden('Draft intake integration unavailable')
        return self.send_policy

    def _outreach_transport(self,target):
        from .apollo_outreach_intake import FixedHostOutreachTransport
        expected=DraftExpectation(self.user_id,self.email_account_id,target['contact_id'],target['sender'],
            target['recipient'],target['subject'],target['body_html'])
        return FixedHostOutreachTransport(load_saved_key(self.expected_email),expected_team_id=self.team_id,
            expected=expected,allow_create=True)

    def outreach_recipients(self,actor):
        """Local list only. Every control is rechecked by the intake before any provider call."""
        from ..db import connect
        self.tasks._owner(actor);policy=self._outreach_policy()
        with connect(self.tasks.database_url) as conn:
            rows=conn.execute("""SELECT p.person_sync_key,p.recipient,p.state FROM apollo_recipient_controls p
                JOIN apollo_company_controls c ON c.company_sync_key=p.company_sync_key
                WHERE p.workspace_id=%s AND NOT p.suppressed AND NOT c.suppressed
                AND p.state NOT IN ('stopped','human_owned') ORDER BY p.updated_at DESC,p.person_sync_key LIMIT 101""",
                (policy.workspace_id,)).fetchall()
        return dict(items=[dict(row) for row in rows[:100]],has_more=len(rows)>100)

    def prepare_outreach(self,actor,*,person_sync_key,contact_id,subject,body_html,reason,retry=False):
        """One exact provider draft plus its review. No decision, release or send."""
        from ..db import connect
        from ..integrations.apollo_sequence_stop import ApolloStopError
        from .apollo_outreach_intake import ApolloOutreachIntake
        self.tasks._owner(actor);policy=self._outreach_policy()
        person_sync_key=policy._key(person_sync_key)
        with connect(self.tasks.database_url) as conn:
            source=conn.execute('SELECT source_task_id FROM attio_sync_intents WHERE request_key=%s',(person_sync_key,)).fetchone()
        if not source or not source['source_task_id']:raise Forbidden('Verified source recipient required')
        # Same exact content replays the same claim, so a second click cannot create a second draft.
        request_key='outreach-'+hashlib.sha256(json.dumps([person_sync_key,contact_id,subject,body_html],
            ensure_ascii=False).encode('utf-8')).hexdigest()
        intake=ApolloOutreachIntake(policy,team_id=self.team_id,user_id=self.user_id,
            email_account_id=self.email_account_id,sender=self.expected_email,transport_factory=self._outreach_transport)
        try:
            return intake.prepare(actor,request_key=request_key,source_task_id=source['source_task_id'],
                person_sync_key=person_sync_key,contact_id=contact_id,subject=subject,body_html=body_html,
                reason=reason,retry=retry)
        except ApolloStopError:
            raise InvalidInput('Invalid draft input') from None

    def activate_recipient(self,actor,*,review_id,expected_digest,reason):
        from .apollo_recipient_policy import ApolloRecipientPolicy
        self.tasks._owner(actor)
        if not isinstance(self.send_policy,ApolloRecipientPolicy):raise Forbidden('Recipient integration unavailable')
        return self.send_policy.activate_for_review(actor,review_id,expected_digest=expected_digest,reason=reason)

    def _executor(self,actor,review_id):
        self.tasks._owner(actor)
        review=ApolloDraftReviews(self.tasks).get(actor,review_id)
        expected=DraftExpectation(**review['snapshot']['expectation'])
        if expected.sender!=self.expected_email:raise Forbidden('Runtime sender mismatch')
        key=load_saved_key(self.expected_email)
        transport=ApolloMailTransport(key,expected_team_id=self.team_id,expected=expected,allow_send=True)
        return ApolloSendAttempts(self.tasks,transport=transport,enabled=True,send_policy=self.send_policy)

    def run_once(self,actor,review_id,*,expected_digest):
        self.tasks._owner(actor)
        # A snapshot/release approval is not recipient eligibility. Fail before
        # credential loading when the live campaign integration is absent.
        if self.send_policy is None:raise Forbidden('Campaign eligibility integration unavailable')
        result=self._executor(actor,review_id).run_once(actor,review_id,expected_digest=expected_digest)
        result=self._with_identity_result(actor,review_id,result)
        return self._with_event_history(actor,result,review_id=str(review_id))

    def observe(self,actor,review_id):
        result=self._executor(actor,review_id).observe(actor,review_id)
        result=self._with_identity_result(actor,review_id,result)
        return self._with_event_history(actor,result,review_id=str(review_id))

    def identity_status(self,actor,review_id):
        """Local persisted identity status, never a credential/provider read."""
        from ..db import connect
        from .service import digest
        from .apollo_recipient_policy import ApolloRecipientPolicy
        self.tasks._owner(actor)
        if not isinstance(self.send_policy,ApolloRecipientPolicy):return {'status':'not_configured'}
        review=ApolloDraftReviews(self.tasks).get(actor,review_id)
        if (review['snapshot']['expectation']['sender']!=self.expected_email
                or digest(review['snapshot'])!=review['digest']):raise Conflict('Review identity context differs')
        with connect(self.tasks.database_url) as conn:
            row=conn.execute('SELECT * FROM apollo_review_identities WHERE review_id=%s',(review['review_id'],)).fetchone()
        if not row:return {'status':'not_observed'}
        evidence=row['evidence']
        if (row['review_digest']!=review['digest'] or row['mailbox_id']!=self.expected_email
                or row['evidence_sha256']!=digest(evidence)
                or evidence.get('status')!='identity_observed'
                or evidence.get('gmail_message_id')!=row['gmail_message_id']
                or evidence.get('apollo_message_id')!=row['apollo_message_id']
                or row['apollo_message_id']!=review['snapshot']['apollo_message_id']):
            raise Conflict('Observed identity integrity mismatch')
        return {'status':'identity_observed','proof_kind':row['proof_kind']}

    def observe_identity(self,actor,review_id,*,expected_digest):
        from ..db import connect
        from ..integrations.apollo_sent_identity import SentIdentityExpectation
        from ..integrations.apollo_sent_readback import ApolloSentReadback
        from ..integrations.apollo_sequence_stop import ApolloSequenceStop
        self.tasks._owner(actor)
        store=self.identity_store()
        review=ApolloDraftReviews(self.tasks).get(actor,review_id)
        if review['digest']!=expected_digest:raise Conflict('Exact reviewed identity required')
        status=self.identity_status(actor,review_id)
        if status['status']=='identity_observed':return status
        with connect(self.tasks.database_url) as conn:
            attempt=conn.execute('SELECT * FROM apollo_send_attempts WHERE review_id=%s',(review['review_id'],)).fetchone()
            if (not attempt or attempt['status']!='completed' or attempt['review_digest']!=expected_digest
                    or attempt['apollo_message_id']!=review['snapshot']['apollo_message_id']):
                raise Forbidden('Completed reviewed send required before identity reads')
        exp=review['snapshot']['expectation']
        expected=SentIdentityExpectation(team_id=self.team_id,user_id=exp['user_id'],
            email_account_id=exp['email_account_id'],contact_id=exp['contact_id'],
            apollo_message_id=review['snapshot']['apollo_message_id'],sender=exp['sender'],recipient=exp['recipient'])
        transport=ApolloSequenceStop(load_saved_key(self.expected_email),
            expected_account_email=self.expected_email,expected_team_id=self.team_id,allow_requests=False)
        def gmail_factory():
            from ..integrations.gmail_oauth import load_gmail_credentials
            from ..integrations.gmail_reader import GmailReader
            credentials=load_gmail_credentials(expected_email=self.expected_email)
            return GmailReader(credentials.token,expected_email=self.expected_email,query='in:sent')
        evidence=ApolloSentReadback(transport._request,gmail_factory,expected=expected,
            subject=exp['subject'],allow_reads=True).read()
        evidence.pop('observation')
        store.record(actor,review_id,expected_digest=expected_digest,proof_kind='fixed_host_read',**evidence)
        return self.identity_status(actor,review_id)

    def _with_identity_result(self,actor,review_id,result):
        from .apollo_recipient_policy import ApolloRecipientPolicy
        if result.get('status')!='completed' or not isinstance(self.send_policy,ApolloRecipientPolicy):return result
        try:
            review=ApolloDraftReviews(self.tasks).get(actor,review_id)
            identity=self.observe_identity(actor,review_id,expected_digest=review['digest'])
            return dict(result,identity_status=identity['status'])
        except Exception as error:
            # Completion remains a historical provider status. Failed identity
            # acquisition neither repeats a send nor invents a reply binding.
            # Only the reader's fixed stage code is exposed, never provider data.
            from ..integrations.apollo_sequence_stop import ApolloStopError
            reason=error.code if isinstance(error,ApolloStopError) and error.code in _IDENTITY_STAGES else 'identity_unconfirmed'
            return dict(result,identity_status='held',identity_reason=reason)
