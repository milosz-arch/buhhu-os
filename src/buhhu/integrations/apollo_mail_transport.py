"""Fixed-host narrow Apollo mail transport, disabled by default.
No draft creation, enrollment, loops or retries. Caller must persist attempt and
supply a separately reviewed exact draft. This does not provide atomic digest CAS.
"""
import http.client
import json
from urllib.parse import urlencode
from .apollo_sequence_stop import ApolloStopError,NotDispatched,_id,_email,_unique_object
from .apollo_draft_check import DraftExpectation,check_draft

class ApolloMailTransport:
    def __init__(self,key,*,expected_team_id,expected,allow_send=False):
        if (type(key) is not str or not key or len(key)>8192 or any(ord(c)<33 or ord(c)>126 for c in key)):
            raise ApolloStopError('invalid_configuration')
        if type(expected) is not DraftExpectation or type(allow_send) is not bool:
            raise ApolloStopError('invalid_configuration')
        self._key=key;self.team_id=_id(expected_team_id);self.expected=expected
        self.expected_email=expected.sender;self.user_id=expected.user_id
        self.email_account_id=expected.email_account_id;self.allow_send=allow_send

    def _request(self,method,path,body=None):
        connection=None
        try:
            connection=http.client.HTTPSConnection('api.apollo.io',timeout=10)
            headers={'x-api-key':self._key,'Accept':'application/json'}
            encoded=None
            if body is not None:
                encoded=json.dumps(body).encode();headers['Content-Type']='application/json'
            connection.request(method,path,body=encoded,headers=headers)
            response=connection.getresponse()
            if response.status!=200:raise ApolloStopError('provider_request_failed')
            raw=response.read(1048577)
            if len(raw)>1048576:raise ApolloStopError('response_too_large')
            try:value=json.loads(raw,object_pairs_hook=_unique_object)
            except (ValueError,UnicodeError,RecursionError):raise ApolloStopError('invalid_response') from None
            if type(value) is not dict:raise ApolloStopError('invalid_response')
            return value
        except (OSError,http.client.HTTPException):raise ApolloStopError('connection_failed') from None
        finally:
            if connection is not None:connection.close()

    def _verify(self):
        if not self.allow_send:raise ApolloStopError('requests_disabled')
        profile=self._request('GET','/api/v1/users/api_profile')
        if (profile.get('team_id')!=self.team_id or profile.get('id')!=self.user_id
                or _email(profile.get('email'))!=self.expected_email):
            raise ApolloStopError('account_identity_mismatch')

    def read_draft(self,message_id):
        message_id=_id(message_id);self._verify()
        query=urlencode({'q_keywords':self.expected.subject,'user_ids[]':self.user_id,
            'emailer_message_stats[]':'drafted','per_page':10,'page':1})
        response=self._request('GET','/api/v1/emailer_messages/search?'+query)
        rows=response.get('emailer_messages')
        if type(rows) is not list or len(rows)>10:raise ApolloStopError('invalid_response')
        matches=[r for r in rows if type(r) is dict and r.get('id')==message_id]
        if len(matches)!=1:raise ApolloStopError('draft_not_uniquely_observed')
        payload={'emailer_message':matches[0]}
        if check_draft(payload,expected=self.expected)['status']!='snapshot_matches':
            raise ApolloStopError('draft_snapshot_mismatch')
        return payload

    def send_now(self,message_id):
        message_id=_id(message_id)
        # Re-read via the fixed-host account-bound path immediately before send.
        # There remains a provider-side read/send race, not an atomic guarantee.
        try:
            self.read_draft(message_id)
        except Exception as exc:
            raise NotDispatched(exc.code if isinstance(exc,ApolloStopError) else 'draft_recheck_failed') from None
        result=self._request('POST','/api/v1/emailer_messages/'+message_id+'/send_now',{})
        ack=result.get('emailer_message')
        if type(ack) is not dict or ack.get('id')!=message_id:raise ApolloStopError('unverified_send_ack')
        return {'id':message_id,'status':ack.get('status')}

    def read_send_status(self,message_id):
        message_id=_id(message_id);self._verify()
        result=self._request('POST','/api/v1/emailer_messages/email_send_status',{'id':message_id})
        if result.get('id')!=message_id:raise ApolloStopError('status_identity_mismatch')
        return {'id':message_id,'status':result.get('status')}
