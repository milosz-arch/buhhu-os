"""Narrow Apollo finish-request transport; disabled by default.

No enrollment, sequence creation, resume, sending, automatic retry or claim that
an accepted request has stopped in-flight mail. Durable orchestration must store
intent first and reconcile requested/uncertain outcomes before any retry.
"""
from dataclasses import dataclass
import http.client
import json
import re
from urllib.parse import urlencode


class ApolloStopError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


class NotDispatched(ApolloStopError):
    """Failed before any mutating request left this process: proven no effect.

    Only code that has not started the POST may raise this. Anything after that
    point stays uncertain and is never repeated.
    """


def _id(value):
    if type(value) is not str or not re.fullmatch(r'[0-9a-f]{24}', value):
        raise ApolloStopError('invalid_provider_id')
    return value


def _email(value):
    if (type(value) is not str or len(value)>254 or not value.isascii()
            or not re.fullmatch(r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~.-]+@[A-Za-z0-9.-]+", value)):
        raise ApolloStopError('invalid_email')
    local, domain = value.split('@')
    if (len(local)>64 or local.startswith('.') or local.endswith('.') or '..' in local
            or '.' not in domain or any(not re.fullmatch(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?',part) for part in domain.split('.'))):
        raise ApolloStopError('invalid_email')
    return local+'@'+domain.lower()


def _unique_object(pairs):
    result={}
    for key,value in pairs:
        if key in result: raise ValueError('duplicate_field')
        result[key]=value
    return result


@dataclass(frozen=True)
class FinishRequestReceipt:
    outcome: str
    sequence_id: str
    contact_id: str
    job_id: str | None = None
    stop_confirmed: bool = False
    retry_allowed: bool = False
    reason: str | None = None


UNCERTAIN_CODES = {'unauthorized', 'forbidden', 'rate_limited', 'provider_error', 'response_too_large',
                   'invalid_response', 'connection_failed', 'unverified_receipt'}


class ApolloSequenceStop:
    def __init__(self, key, *, expected_account_email, expected_team_id,
                 allow_requests=False):
        if (type(key) is not str or not key or len(key)>8192
                or any(ord(c)<33 or ord(c)>126 for c in key)):
            raise ApolloStopError('invalid_configuration')
        self._key=key
        self.expected_email=_email(expected_account_email)
        self.team_id=_id(expected_team_id)
        if type(allow_requests) is not bool:
            raise ApolloStopError('invalid_configuration')
        self.allow_requests=allow_requests

    def _request(self, method, path):
        connection=None
        try:
            connection=http.client.HTTPSConnection('api.apollo.io',timeout=10)
            connection.request(method,path,headers={'x-api-key':self._key,'Accept':'application/json'})
            response=connection.getresponse()
            if response.status!=200:
                code={401:'unauthorized',403:'forbidden',429:'rate_limited'}.get(response.status,'provider_error')
                raise ApolloStopError(code)
            raw=response.read(1048577)
            if len(raw)>1048576: raise ApolloStopError('response_too_large')
            try: value=json.loads(raw,object_pairs_hook=_unique_object)
            except (ValueError,UnicodeError,RecursionError): raise ApolloStopError('invalid_response') from None
            if type(value) is not dict: raise ApolloStopError('invalid_response')
            return value
        except (OSError,http.client.HTTPException):
            raise ApolloStopError('connection_failed') from None
        finally:
            if connection is not None: connection.close()

    def _verified_binding(self, sequence_id, contact_id, expected_contact_email):
        profile=self._request('GET','/api/v1/users/api_profile')
        if (profile.get('team_id')!=self.team_id or type(profile.get('email')) is not str
                or _email(profile['email'])!=self.expected_email):
            raise ApolloStopError('account_identity_mismatch')
        user_id=_id(profile.get('id'))
        value=self._request('GET','/api/v1/contacts/'+contact_id)
        contact=value.get('contact')
        if (type(contact) is not dict or contact.get('id')!=contact_id
                or _email(contact.get('email'))!=expected_contact_email):
            raise ApolloStopError('contact_identity_mismatch')
        memberships=contact.get('emailer_campaign_ids')
        if (type(memberships) is not list or len(memberships)>1000
                or any(type(v) is not str or not re.fullmatch(r'[0-9a-f]{24}',v) for v in memberships)
                or sequence_id not in memberships):
            raise ApolloStopError('sequence_membership_not_verified')
        return user_id

    def request_finish(self, *, sequence_id, contact_id, expected_contact_email):
        # This transport is not an authorization layer. Keep disabled until the
        # existing Core stop-intent workflow supplies verified, persisted IDs.
        try:
            sequence_id,contact_id=_id(sequence_id),_id(contact_id)
            expected_contact_email=_email(expected_contact_email)
            if not self.allow_requests: raise ApolloStopError('requests_disabled')
            user_id=self._verified_binding(sequence_id,contact_id,expected_contact_email)
        except Exception as exc:
            raise NotDispatched(exc.code if isinstance(exc,ApolloStopError) else 'binding_check_failed') from None
        query=urlencode([('emailer_campaign_ids[]',sequence_id),('contact_ids[]',contact_id),('mode','mark_as_finished')])
        try:
            result=self._request('POST','/api/v1/emailer_campaigns/remove_or_stop_contact_ids?'+query)
            if 'entity_progress_job' in result:
                job_id=self._job_receipt(result['entity_progress_job'],sequence_id,contact_id,user_id)
            else:
                job_id=self._contact_receipt(result,sequence_id,contact_id,expected_contact_email)
        except ApolloStopError as exc:
            # A missing/failed/malformed acknowledgement cannot prove whether the
            # mutation was applied. Never print provider response bodies (which
            # may echo API credentials), and never automatically resubmit.
            return FinishRequestReceipt('uncertain',sequence_id,contact_id,reason=exc.code if exc.code in UNCERTAIN_CODES else 'unverified_receipt')
        return FinishRequestReceipt('requested',sequence_id,contact_id,job_id)

    @staticmethod
    def _job_receipt(job,sequence_id,contact_id,user_id):
        if (type(job) is not dict or job.get('job_type')!='sequence_remove_stop_contacts'
                or job.get('entity_ids')!=[contact_id] or job.get('user_id')!=user_id):
            raise ApolloStopError('unverified_receipt')
        params=job.get('params')
        if (type(params) is not dict or params.get('sequence_ids')!=[sequence_id]
                or params.get('mode')!='mark_as_finished'):
            raise ApolloStopError('unverified_receipt')
        return _id(job.get('id'))

    @staticmethod
    def _contact_receipt(result,sequence_id,contact_id,expected_contact_email):
        """Documented synchronous response: the exact contact's status record.

        Its ID fills the receipt column. This is still only a request receipt;
        the separate scoped readback is what records an observed state.
        """
        contacts=result.get('contacts')
        if type(contacts) is not list or len(contacts)!=1 or type(contacts[0]) is not dict:
            raise ApolloStopError('unverified_receipt')
        contact=contacts[0]
        if contact.get('id')!=contact_id or _email(contact.get('email'))!=expected_contact_email:
            raise ApolloStopError('unverified_receipt')
        statuses=contact.get('contact_campaign_statuses')
        if type(statuses) is not list:raise ApolloStopError('unverified_receipt')
        matching=[s for s in statuses if type(s) is dict and s.get('emailer_campaign_id')==sequence_id]
        if len(matching)!=1 or matching[0].get('status')!='finished':
            raise ApolloStopError('unverified_receipt')
        return _id(matching[0].get('id'))
