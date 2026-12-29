"""Independent contract regressions beyond Gemini's own happy-path suite."""
import copy
from unittest.mock import patch
import pytest
from buhhu.integrations.reply_routing import propose_reply_route,RoutingInputError
from test_reply_routing import _make_entry

RAW=b'From: buyer@kestrel.example.invalid\r\nIn-Reply-To: <outbound-01@example.invalid>\r\n\r\nHello'

def route(raw=RAW,index=None,thread=None):
    return propose_reply_route(raw,mailbox_id='mb_primary',provider_thread_id=thread,outbound_index=[_make_entry()] if index is None else index)

@pytest.mark.parametrize('field,value',[
 ('company_id','ABCDEFAB-0000-4000-8000-000000000001'),
 ('rfc_message_id','<out\x00bound@example.invalid>'),
 ('recipient','x'*65+'@example.invalid'),
 ('recipient','buyer@'+('x'*64)+'.invalid'),
 ('recipient','buyer@invalid!domain.invalid')])
def test_noncanonical_or_unbounded_index_fields_are_rejected(field,value):
    with pytest.raises(RoutingInputError):route(index=[_make_entry(**{field:value})])

def test_malformed_id_warning_is_not_a_routing_candidate():
    raw=RAW.replace(b'In-Reply-To: <outbound-01@example.invalid>',b'In-Reply-To: malformed-id')
    assert route(raw,thread='th_12345')['status']=='held'

def test_address_warning_cannot_be_discarded_to_match_remaining_sender():
    raw=RAW.replace(b'From: buyer@kestrel.example.invalid',b'From: buyer@kestrel.example.invalid, invalid-sender')
    assert route(raw)['status']=='held'

def test_conflicting_evidence_preserves_all_candidates_even_with_sender_difference():
    second=_make_entry(message_id='00000000-0000-4000-8000-000000000004',contact_id='00000000-0000-4000-8000-000000000005',recipient='other@company.invalid',provider_thread_id='other-thread',rfc_message_id='<other@company.invalid>')
    raw=RAW.replace(b'\r\n\r\n',b'\r\nReferences: <other@company.invalid>\r\n\r\n')
    result=route(raw,index=[_make_entry(),second])
    assert result['status']=='ambiguous' and len(result['candidates'])==2

def test_blank_auto_submitted_is_not_an_ordinary_reply():
    raw=RAW.replace(b'\r\n\r\n',b'\r\nAuto-Submitted: \r\n\r\n')
    assert route(raw)['status']=='held'


def test_no_subject_or_domain_guessing_and_mailbox_isolation():
    assert route(b'From: buyer@kestrel.example.invalid\r\nSubject: Re: outbound-01\r\n\r\nHi')['status']=='unmatched'
    assert route(index=[_make_entry(mailbox_id='another-mailbox')],thread='th_12345')['status']=='unmatched'

def test_index_is_immutable_and_parser_runs_once():
    index=[_make_entry()];original=copy.deepcopy(index)
    from buhhu.integrations.inbound_parser import parse_inbound_email
    with patch('buhhu.integrations.reply_routing.parse_inbound_email',wraps=parse_inbound_email) as parse:
        route(index=index)
        parse.assert_called_once()
    assert index==original

@pytest.mark.parametrize('value',['<<outbound@example.invalid>>','<outbound@@example.invalid>','<outbound@example>suffix'])
def test_index_message_id_is_exactly_one_identifier(value):
    with pytest.raises(RoutingInputError):route(index=[_make_entry(rfc_message_id=value)])
