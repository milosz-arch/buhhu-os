"""Scoped Apollo search → exact Apollo ID → sender Gmail RAW identity evidence.

Subject is only a discovery filter, never an identity match. Production callers
must supply fixed-host Apollo and Gmail transports. No sends or DB writes here.
"""
from urllib.parse import urlencode

from .apollo_sent_identity import SentIdentityExpectation, observe_sent_identity
from .apollo_sequence_stop import ApolloStopError, _email
from .gmail_raw_adapter import decode_gmail_raw


def _opaque(value):
    return (type(value) is str and 1 <= len(value) <= 200 and value.isascii()
            and value not in ('.', '..') and not any(ord(c) < 33 or ord(c) == 127 for c in value))


class ApolloSentReadback:
    def __init__(self, request_json, gmail_reader_factory, *, expected, subject, allow_reads=False):
        if (not callable(request_json) or not callable(gmail_reader_factory)
                or type(expected) is not SentIdentityExpectation or type(allow_reads) is not bool
                or type(subject) is not str or not subject.strip() or len(subject) > 998
                or any(ord(c) < 32 or ord(c) == 127 for c in subject)):
            raise ApolloStopError('invalid_configuration')
        expected.__post_init__()
        self.request_json = request_json
        self.gmail_reader_factory = gmail_reader_factory
        self.expected = expected
        self.subject = subject
        self.allow_reads = allow_reads

    def read(self):
        if not self.allow_reads:
            raise ApolloStopError('reads_disabled')
        expected = self.expected
        stage = 'apollo_profile_unverified'
        try:
            profile = self.request_json('GET', '/api/v1/users/api_profile')
            if (type(profile) is not dict or profile.get('id') != expected.user_id
                    or profile.get('team_id') != expected.team_id
                    or _email(profile.get('email')) != expected.sender):
                raise ValueError()
            stage = 'apollo_search_unverified'
            message = None
            for page in range(1, 6):
                result = self.request_json('GET', '/api/v1/emailer_messages/search?' + urlencode(
                    {'q_keywords': self.subject, 'page': page, 'per_page': 100}))
                rows = result.get('emailer_messages') if type(result) is dict else None
                if type(rows) is not list or len(rows) > 100 or any(type(r) is not dict for r in rows):
                    raise ValueError()
                # Inspect the complete fetched page before accepting an exact ID.
                # Owner decision: stop at its first page; do not claim uniqueness
                # across pages we did not read.
                matches = [r for r in rows if r.get('id') == expected.apollo_message_id]
                if len(matches) > 1:
                    raise ValueError()
                if matches:
                    message = matches[0]
                    break
                if len(rows) < 100:
                    break
            if message is None:
                raise ValueError()
            stage = 'sent_identity_unconfirmed'
            if (message.get('user_id') != expected.user_id
                    or message.get('email_account_id') != expected.email_account_id
                    or message.get('contact_id') != expected.contact_id
                    or _email(message.get('from_email')) != expected.sender
                    or _email(message.get('to_email')) != expected.recipient
                    or message.get('status') != 'completed'):
                raise ValueError()
            stage = 'provider_identity_missing'
            message_id, thread_id = message.get('provider_message_id'), message.get('provider_thread_id')
            if not _opaque(message_id) or not _opaque(thread_id):
                raise ValueError()
            stage = 'gmail_identity_unverified'
            reader = self.gmail_reader_factory()
            mailbox = reader.verify_mailbox_exact()
            if _email(mailbox) != expected.sender:
                raise ValueError()
            stage = 'gmail_raw_unverified'
            response = reader.get_raw_message(message_id=message_id)
            if (type(response) is not dict or response.get('id') != message_id
                    or response.get('threadId') != thread_id):
                raise ValueError()
            raw = decode_gmail_raw(mailbox, response)
            stage = 'identity_evidence_held'
            observation = observe_sent_identity(expected=expected, profile=profile,
                apollo_message=message, gmail_mailbox=mailbox, gmail_message_id=message_id,
                gmail_thread_id=thread_id, raw_message=raw['raw_message'])
            if observation['status'] != 'identity_observed':
                raise ValueError()
            # Keep the transient proof small; no unrelated search records/body.
            return dict(profile={k: profile[k] for k in ('id', 'team_id', 'email')},
                apollo_message={k: message[k] for k in ('id', 'user_id', 'email_account_id',
                    'contact_id', 'from_email', 'to_email', 'status', 'provider_message_id', 'provider_thread_id')},
                gmail_mailbox=mailbox, gmail_message_id=message_id, gmail_thread_id=thread_id,
                raw_message=raw['raw_message'], observation=observation)
        except Exception:
            raise ApolloStopError(stage) from None
