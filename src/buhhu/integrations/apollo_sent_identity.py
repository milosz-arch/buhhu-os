"""Pure cross-provider identity observation; never a send/approval/delivery grant.

Callers must obtain Apollo and Gmail responses through account-bound fixed-host
transports. This checks supplied evidence, not its provenance. A matching identity
does not prove approved body equality, inbox placement or sender authenticity.
No Core IDs are manufactured here; durable Core binding is a separate boundary.
"""
from dataclasses import dataclass
import hashlib
import re

from .apollo_sequence_stop import ApolloStopError, _email, _id
from .inbound_parser import InboundParseError, parse_inbound_email


@dataclass(frozen=True)
class SentIdentityExpectation:
    team_id: str
    user_id: str
    email_account_id: str
    contact_id: str
    apollo_message_id: str
    sender: str
    recipient: str

    def __post_init__(self):
        for name in ('team_id', 'user_id', 'email_account_id', 'contact_id', 'apollo_message_id'):
            _id(getattr(self, name))
        for name in ('sender', 'recipient'):
            if _email(getattr(self, name)) != getattr(self, name):
                raise ApolloStopError('noncanonical_email')


def observe_sent_identity(*, expected, profile, apollo_message, gmail_mailbox,
                          gmail_message_id, gmail_thread_id, raw_message):
    """Observe completed Apollo identity against RAW from the sender's Gmail.

    Gmail IDs deliberately follow the bounded opaque-ID contract, not a guessed
    hex format. RAW is decoded by the existing bounded parser. Never match on
    subject, names, absent fields or recipient-mailbox internal Gmail IDs.
    """
    if type(expected) is not SentIdentityExpectation:
        raise ApolloStopError('invalid_expectation')

    def held(reason):
        return {'status': 'held', 'reason': reason, 'send_authorized': False,
                'inbox_placement_confirmed': False}

    def email_matches(value, wanted):
        try:
            return _email(value) == wanted
        except ApolloStopError:
            return False

    def opaque(value):
        return (type(value) is str and 1 <= len(value) <= 200 and value.isascii()
                and not any(c.isspace() or ord(c) < 33 or ord(c) == 127 for c in value))

    if (type(profile) is not dict or profile.get('id') != expected.user_id
            or profile.get('team_id') != expected.team_id
            or not email_matches(profile.get('email'), expected.sender)
            or not email_matches(gmail_mailbox, expected.sender)):
        return held('account_identity_mismatch')
    if not opaque(gmail_message_id) or not opaque(gmail_thread_id):
        return held('invalid_gmail_identity')
    if type(apollo_message) is not dict:
        return held('invalid_apollo_message')
    for field in ('user_id', 'email_account_id', 'contact_id'):
        if apollo_message.get(field) != getattr(expected, field):
            return held('apollo_identity_mismatch')
    if apollo_message.get('id') != expected.apollo_message_id:
        return held('apollo_identity_mismatch')
    if (not email_matches(apollo_message.get('from_email'), expected.sender)
            or not email_matches(apollo_message.get('to_email'), expected.recipient)):
        return held('apollo_envelope_mismatch')
    if apollo_message.get('status') != 'completed':
        return held('apollo_completion_unconfirmed')
    if not apollo_message.get('provider_message_id') or not apollo_message.get('provider_thread_id'):
        return held('provider_identity_missing')
    if (apollo_message.get('provider_message_id') != gmail_message_id
            or apollo_message.get('provider_thread_id') != gmail_thread_id):
        return held('provider_identity_mismatch')
    if type(raw_message) is not bytes:
        return held('invalid_raw_message')
    try:
        parsed = parse_inbound_email(raw_message)
    except InboundParseError:
        return held('invalid_raw_message')
    # Conservative identity observation: malformed/duplicate headers stay held.
    if parsed.warnings:
        return held('raw_parser_warnings')
    if (len(parsed.from_addresses) != 1 or len(parsed.to_addresses) != 1
            or parsed.cc_addresses
            or not email_matches(parsed.from_addresses[0].address, expected.sender)
            or not email_matches(parsed.to_addresses[0].address, expected.recipient)):
        return held('gmail_envelope_mismatch')
    rfc_id = parsed.message_id
    if (type(rfc_id) is not str or len(rfc_id) > 1000 or not rfc_id.isascii()
            or not re.fullmatch(r'<[^<>\s@\x00-\x1f\x7f]+@[^<>\s@\x00-\x1f\x7f]+>', rfc_id)):
        return held('missing_or_invalid_rfc_identity')
    return {'status': 'identity_observed', 'reason': 'sender_mailbox_ids_agree',
            'apollo_message_id': expected.apollo_message_id,
            'gmail_message_id': gmail_message_id, 'gmail_thread_id': gmail_thread_id,
            'rfc_message_id': rfc_id, 'raw_sha256': hashlib.sha256(raw_message).hexdigest(),
            'send_authorized': False, 'inbox_placement_confirmed': False}
