"""Compare a caller-supplied provider draft to an exact expected snapshot.

Not an approval, sender authentication, release grant or TOCTOU protection.
Production callers must load expectations from immutable approved Core versions,
verify provider provenance/freshness, and enforce the release boundary separately.
Only a single-recipient, no-attachment fixture is currently supported explicitly.
No normalization of HTML, subject or local email parts; no network or effects.
"""
from dataclasses import dataclass
import hashlib
import json
from .apollo_sequence_stop import ApolloStopError,_id,_email


@dataclass(frozen=True)
class DraftExpectation:
    user_id: str
    email_account_id: str
    contact_id: str
    sender: str
    recipient: str
    subject: str
    body_html: str
    tracking_enabled: bool = False
    click_tracking_enabled: bool | None = False
    open_tracking_enabled: bool | None = False

    def __post_init__(self):
        for name in ('user_id','email_account_id','contact_id'):_id(getattr(self,name))
        for name in ('sender','recipient'):
            if _email(getattr(self,name))!=getattr(self,name):
                raise ApolloStopError('noncanonical_email')
        if (type(self.subject) is not str or not 1<=len(self.subject)<=998
                or any(ord(c)<32 or ord(c)==127 for c in self.subject)):
            raise ApolloStopError('invalid_subject')
        if (type(self.body_html) is not str or not self.body_html or len(self.body_html)>100000
                or any(ord(c)<32 and c not in '\r\n\t' for c in self.body_html)):
            raise ApolloStopError('invalid_body')
        if type(self.tracking_enabled) is not bool:raise ApolloStopError('invalid_tracking')
        for value in (self.click_tracking_enabled,self.open_tracking_enabled):
            if value is not None and type(value) is not bool:raise ApolloStopError('invalid_tracking')


def check_draft(payload,*,expected):
    if type(expected) is not DraftExpectation:raise ApolloStopError('invalid_expectation')
    def held(reason):
        return {'status':'held','reason':reason,'apollo_message_id':None,
            'snapshot_sha256':None,'send_authorized':False}
    if type(payload) is not dict or type(payload.get('emailer_message')) is not dict:
        return held('invalid_draft_payload')
    draft=payload['emailer_message']
    try:message_id=_id(draft.get('id'))
    except ApolloStopError:return held('invalid_message_identity')
    if draft.get('status')!='drafted':return held('not_unsent_draft')
    for name in ('user_id','email_account_id','contact_id'):
        if draft.get(name)!=getattr(expected,name):return held('draft_identity_mismatch')
    try:
        if _email(draft.get('from_email'))!=expected.sender or _email(draft.get('to_email'))!=expected.recipient:
            return held('draft_envelope_mismatch')
    except ApolloStopError:return held('draft_envelope_mismatch')
    recipients=draft.get('recipients')
    if type(recipients) is not list or len(recipients)!=1 or type(recipients[0]) is not dict:
        return held('draft_envelope_mismatch')
    recipient=recipients[0]
    try:email=_email(recipient.get('email'))
    except ApolloStopError:return held('draft_envelope_mismatch')
    if (recipient.get('recipient_type_cd')!='to' or email!=expected.recipient
            or recipient.get('contact_id')!=expected.contact_id):return held('draft_envelope_mismatch')
    # Require explicit empty arrays, rather than assuming missing CC/BCC/attachments.
    for name in ('cc_emails','bcc_emails','attachment_ids'):
        if type(draft.get(name)) is not list or draft[name]:return held('unsupported_extra_delivery_fields')
    if 'send_from' in draft:
        sender=draft['send_from']
        if type(sender) is not dict:return held('draft_envelope_mismatch')
        try:email=_email(sender.get('email'))
        except ApolloStopError:return held('draft_envelope_mismatch')
        if email!=expected.sender:return held('draft_envelope_mismatch')
        # Nested user_id is optional/null in owned provider evidence. Top-level
        # user_id and email_account_id remain mandatory exact identity checks.
        if sender.get('user_id') is not None and sender['user_id']!=expected.user_id:
            return held('draft_envelope_mismatch')
    if draft.get('subject')!=expected.subject or draft.get('body_html')!=expected.body_html:
        return held('stored_content_differs')
    for name,wanted in (('enable_tracking',expected.tracking_enabled),
            ('click_tracking_enabled',expected.click_tracking_enabled),
            ('open_tracking_enabled',expected.open_tracking_enabled)):
        if name not in draft or draft[name] is not wanted:
            return held('tracking_differs_or_unknown')
    if draft.get('appendment_html') not in (None,''):
        return held('unreviewed_appendment')
    snapshot={'apollo_message_id':message_id,'user_id':expected.user_id,
        'email_account_id':expected.email_account_id,'contact_id':expected.contact_id,
        'sender':expected.sender,'recipient':expected.recipient,'subject':expected.subject,
        'body_html':expected.body_html,'tracking_enabled':expected.tracking_enabled,
        'click_tracking_enabled':expected.click_tracking_enabled,
        'open_tracking_enabled':expected.open_tracking_enabled,
        'attachment_ids':[],'cc_emails':[],'bcc_emails':[]}
    fingerprint=hashlib.sha256(json.dumps(snapshot,sort_keys=True,separators=(',',':'),ensure_ascii=True).encode()).hexdigest()
    return {'status':'snapshot_matches','reason':'exact_draft_snapshot_observed',
        'apollo_message_id':message_id,'snapshot_sha256':fingerprint,'send_authorized':False,
        'secondary_tracking_known':expected.click_tracking_enabled is not None and expected.open_tracking_enabled is not None}
