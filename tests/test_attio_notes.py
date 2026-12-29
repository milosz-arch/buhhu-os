import json
from unittest.mock import Mock, patch

import pytest

from buhhu.integrations.attio_notes import AttioNotes
from buhhu.integrations.attio_records import AttioRecordError

W = '00000000-0000-4000-8000-000000000001'
O = {'people': '00000000-0000-4000-8000-000000000002',
     'companies': '00000000-0000-4000-8000-000000000003'}
P = '00000000-0000-4000-8000-000000000004'
N = '00000000-0000-4000-8000-000000000005'
OTHER = '00000000-0000-4000-8000-000000000006'
ARGS = dict(parent_record_id=P, expected_email='Owner@example.invalid',
            title='Buhhu — zdarzenie', content='Decyzja operatora.\nStop niepotwierdzony.')


def client(**kwargs):
    return AttioNotes('fictional-token', workspace_slug='fictional',
        workspace_id=W, object_ids=O, **kwargs)


def profile():
    return dict(active=True, workspace_slug='fictional', workspace_id=W,
                scope='note:read-write object_configuration:read record_permission:read-write')


def person():
    return {'data': {'id': dict(workspace_id=W, object_id=O['people'], record_id=P),
                     'values': {'email_addresses': [{'email_address': ARGS['expected_email']}]}}}


def note():
    return {'data': dict(id=dict(workspace_id=W, note_id=N), parent_object='people',
        parent_record_id=P, title=ARGS['title'], content_plaintext=ARGS['content'])}


@pytest.fixture
def wire():
    with patch('buhhu.integrations.attio_records.http.client.HTTPSConnection') as factory:
        yield factory


def respond(wire, *items):
    responses = []
    for item in items:
        response = Mock(status=200)
        response.read.return_value = json.dumps(item).encode()
        responses.append(response)
    wire.return_value.getresponse.side_effect = responses


def paths(wire):
    return [c.args[:2] for c in wire.return_value.request.call_args_list]


def test_append_uses_fixed_host_verified_person_and_only_one_create(wire):
    respond(wire, profile(), person(), note())
    receipt = client(allow_writes=True).append_note(**ARGS)
    assert (receipt.workspace_id, receipt.parent_record_id, receipt.note_id) == (W, P, N)
    assert paths(wire) == [('GET', '/v2/self'), ('GET', '/v2/objects/people/records/' + P),
                           ('POST', '/v2/notes')]
    assert all(c.args == ('api.attio.com',) and c.kwargs == {'timeout': 10}
               for c in wire.call_args_list)
    body = json.loads(wire.return_value.request.call_args.kwargs['body'])
    assert body == {'data': dict(parent_object='people', parent_record_id=P,
        title=ARGS['title'], format='plaintext', content=ARGS['content'])}
    assert 'token' not in repr(receipt) and ARGS['content'] not in repr(receipt)


@pytest.mark.parametrize('read', [False, True])
def test_disabled_validates_then_does_zero_io(wire, read):
    method = client().read_note if read else client().append_note
    args = dict(ARGS, **({'note_id': N} if read else {}))
    with pytest.raises(AttioRecordError, match='reads_disabled|writes_disabled'):
        method(**args)
    wire.assert_not_called()


@pytest.mark.parametrize('field,value', [('parent_record_id', '../record'),
    ('parent_record_id', None), ('expected_email', 'Owner@example.invalid\nsecret'),
    ('expected_email', 'bad'), ('title', ''), ('title', 'x\nsecret'),
    ('title', 'x' * 201), ('content', ''), ('content', '  '), ('content', None),
    ('content', 'x\r\ny'), ('content', '\x00secret'), ('content', 'x' * 20001)])
@pytest.mark.parametrize('enabled', [False, True])
def test_all_invalid_arguments_prevent_http_even_when_disabled(wire, field, value, enabled):
    with pytest.raises(AttioRecordError):
        client(allow_writes=enabled).append_note(**dict(ARGS, **{field: value}))
    wire.assert_not_called()


@pytest.mark.parametrize('field,value', [('allow_writes', 1), ('allow_reads', 0),
    ('allow_writes', 'true'), ('allow_reads', None)])
def test_flags_are_strict_booleans(wire, field, value):
    with pytest.raises(AttioRecordError, match='invalid_configuration'):
        client(**{field: value})
    wire.assert_not_called()


@pytest.mark.parametrize('change', [dict(active=False), dict(workspace_id=OTHER),
    dict(workspace_slug='other'), dict(scope='object_configuration:read record_permission:read-write'),
    dict(scope='note:read object_configuration:read record_permission:read'),
    dict(scope='note:read-write'), dict(scope=None)])
def test_wrong_profile_or_missing_scope_prevents_person_access(wire, change):
    respond(wire, dict(profile(), **change))
    with pytest.raises(AttioRecordError):
        client(allow_writes=True).append_note(**ARGS)
    assert paths(wire) == [('GET', '/v2/self')]


@pytest.mark.parametrize('case', ['record', 'workspace', 'object', 'email', 'values'])
def test_mismatched_parent_prevents_create(wire, case):
    p = person()
    if case == 'record': p['data']['id']['record_id'] = OTHER
    if case == 'workspace': p['data']['id']['workspace_id'] = OTHER
    if case == 'object': p['data']['id']['object_id'] = O['companies']
    if case == 'email': p['data']['values']['email_addresses'][0]['email_address'] = 'owner@example.invalid'
    if case == 'values': p['data']['values'] = []
    respond(wire, profile(), p)
    with pytest.raises(AttioRecordError):
        client(allow_writes=True).append_note(**ARGS)
    assert len(paths(wire)) == 2 and all(m == 'GET' for m, _ in paths(wire))


@pytest.mark.parametrize('case', ['note', 'workspace', 'parent', 'object', 'title', 'content', 'shape'])
def test_unverifiable_mutation_receipt_is_uncertain_and_never_retried(wire, case):
    n = note()
    if case == 'note': n['data']['id']['note_id'] = 'bad'
    if case == 'workspace': n['data']['id']['workspace_id'] = OTHER
    if case == 'parent': n['data']['parent_record_id'] = OTHER
    if case == 'object': n['data']['parent_object'] = 'companies'
    if case == 'title': n['data']['title'] = 'other'
    if case == 'content': n['data']['content_plaintext'] = 'other'
    if case == 'shape': n = []
    respond(wire, profile(), person(), n)
    with pytest.raises(AttioRecordError) as error:
        client(allow_writes=True).append_note(**ARGS)
    assert error.value.uncertain
    assert len(paths(wire)) == 3
    assert ARGS['expected_email'] not in str(error.value)


def test_transport_failure_after_post_has_safe_error_and_no_retry(wire):
    respond(wire, profile(), person())
    requests = wire.return_value.request
    requests.side_effect = [None, None, OSError('fictional-token private payload')]
    with pytest.raises(AttioRecordError) as error:
        client(allow_writes=True).append_note(**ARGS)
    assert str(error.value) == 'transport_failed' and error.value.uncertain
    assert len(paths(wire)) == 3


def test_exact_note_can_be_read_back_with_read_only_permissions(wire):
    p = profile()
    p['scope'] = 'note:read object_configuration:read record_permission:read'
    respond(wire, p, person(), note())
    receipt = client(allow_reads=True).read_note(note_id=N, **ARGS)
    assert receipt.note_id == N
    assert paths(wire)[-1] == ('GET', '/v2/notes/' + N)
    assert all(m == 'GET' for m, _ in paths(wire))


def test_readback_rejects_wrong_note_id(wire):
    n = note()
    n['data']['id']['note_id'] = OTHER
    respond(wire, profile(), person(), n)
    with pytest.raises(AttioRecordError, match='note_receipt_unverified') as error:
        client(allow_reads=True).read_note(note_id=N, **ARGS)
    assert not error.value.uncertain
