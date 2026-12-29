"""Protected panel acceptance, fake provider boundaries, real isolated PostgreSQL.

Research and assessment enter through the approved owner-run SweepLab services
(the CLI's entry points). All owner decisions/mutations then use real HTTP forms.
Positive provider fixtures reuse repository contracts, NOT new live API evidence.
"""
from contextlib import ExitStack
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest

from buhhu.bd.apollo_runtime import ApolloRuntime
from buhhu.bd.review_server import ReviewServer
from buhhu.bd.service import BDService, CHECKS
from buhhu.bd.sweep_lab import SweepLabResearch
from buhhu.db import connect
from buhhu.integrations.attio_records import RecordReceipt
from buhhu.integrations.attio_notes import NoteReceipt
from buhhu.integrations.apollo_sequence_stop import FinishRequestReceipt
from test_apollo_draft_check import E, payload
from test_apollo_review_identity import evidence
from test_known_thread_read import reply_raw
from test_review_server import running, bootstrap, request
from test_sweep_lab import record as research_record
from test_attio_sync_intents import fake_client, WORKSPACE_ID, OBJECT_IDS, COMPANY_RECORD_ID, RECORD_ID


SEQ = '6' * 24


class Forms(HTMLParser):
    def __init__(self, html):
        super().__init__(convert_charrefs=True)
        self.forms = []; self.current = None; self.select = None
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == 'form':
            self.current = dict(action=a.get('action'), data={}, buttons=[])
            self.forms.append(self.current)
        if self.current is None: return
        if tag in ('input', 'textarea') and a.get('name'):
            self.current['data'][a['name']] = a.get('value', '')
        if tag == 'button' and a.get('name'):
            self.current['buttons'].append((a['name'], a.get('value', '')))
        if tag == 'select': self.select = a.get('name')
        if tag == 'option' and self.select and self.select not in self.current['data']:
            self.current['data'][self.select] = a.get('value', '')

    def handle_endtag(self, tag):
        if tag == 'form': self.current = None
        if tag == 'select': self.select = None


def get(flow, path):
    status, headers, html = request(flow.server, path=path, cookie=flow.cookie)
    assert status == 200, (path, status)
    assert headers['Cache-Control'] == 'no-store'
    assert "default-src 'none'" in headers['Content-Security-Policy']
    return html


def click(flow, html, action, **values):
    matches = [f for f in Forms(html).forms if f['action'] == action
               and all(name not in dict(f['buttons']) or (name, value) in f['buttons']
                       for name, value in values.items())]
    assert matches, ('Missing rendered form', action)
    form = matches[0]
    assert set(values) <= set(form['data']) | {k for k, _ in form['buttons']}
    return request(flow.server, 'POST', action, data=dict(form['data'], **values),
                   cookie=flow.cookie, origin=flow.server.origin)


@pytest.fixture
def flow(service, owner):
    source = SweepLabResearch(service).record(owner, research_record())
    counter = dict(draft=0, send=0, finish=0, note=0, person=0)
    client = fake_client()
    client.create_company.return_value = RecordReceipt('companies', WORKSPACE_ID,
        OBJECT_IDS['companies'], COMPANY_RECORD_ID, True)
    def create_person(**kwargs):
        counter['person'] += 1
        return RecordReceipt('people', WORKSPACE_ID, OBJECT_IDS['people'],
                             RECORD_ID if counter['person'] == 1 else str(uuid4()), True)
    client.create_person.side_effect = create_person
    transport = Mock(allow_send=True, expected_email=E.sender, user_id=E.user_id,
                     email_account_id=E.email_account_id)
    def provider(method, path, body=None):
        if (method, path) == ('GET', '/api/v1/users/api_profile'):
            return dict(id=E.user_id, team_id='5' * 24, email=E.sender)
        if (method, path) == ('GET', '/api/v1/contacts/' + E.contact_id):
            return {'contact': dict(id=E.contact_id, email=E.recipient, emailer_campaign_ids=[SEQ],
                contact_campaign_statuses=[dict(id='status-1', emailer_campaign_id=SEQ,
                    status='finished' if counter['finish'] else 'active')])}
        assert (method, path) == ('POST', '/api/v1/emailer_messages')
        counter['draft'] += 1
        return payload()
    transport.request_json.side_effect = provider
    transport.read_draft.side_effect = lambda mid: payload()
    def send(mid):
        counter['send'] += 1
        return dict(id=mid, status='scheduled')
    transport.send_now.side_effect = send
    transport.read_send_status.side_effect = lambda mid: dict(id=mid, status='completed')
    stop = Mock(allow_requests=True, team_id='5' * 24, expected_email=E.sender)
    stop._request.side_effect = provider
    def finish(**kwargs):
        counter['finish'] += 1
        return FinishRequestReceipt('requested', SEQ, E.contact_id, '7' * 24)
    stop.request_finish.side_effect = finish
    identity = evidence(); identity.pop('proof_kind'); identity['observation'] = {}
    gmail = Mock()
    gmail.verify_mailbox_exact.return_value = E.sender
    gmail.get_thread_minimal.return_value = [dict(id='gmail-message', labels=['SENT']),
                                           dict(id='reply-id', labels=['INBOX'])]
    import base64
    gmail.get_raw_message.return_value = dict(id='reply-id', threadId='gmail-thread',
        raw=base64.urlsafe_b64encode(reply_raw()).decode())
    writer = Mock()
    def note(**kwargs):
        counter['note'] += 1
        return NoteReceipt(WORKSPACE_ID, str(uuid4()), kwargs['parent_record_id'])
    writer.append_note.side_effect = note
    executor = ApolloRuntime(service, expected_email=E.sender, team_id='5' * 24,
        attio_workspace_id=WORKSPACE_ID, attio_workspace_slug='fixture-workspace', attio_object_ids=dict(OBJECT_IDS),
        user_id=E.user_id, email_account_id=E.email_account_id)
    server = ReviewServer(BDService(service.database_url, tasks=service), apollo_executor=executor)
    with ExitStack() as stack:
        network = stack.enter_context(patch('http.client.HTTPSConnection', side_effect=AssertionError('No live HTTP')))
        for target, value in (
                ('buhhu.bd.apollo_runtime.load_saved_key', 'fictional-key'),
                ('buhhu.integrations.attio_records.AttioRecords', client),
                ('buhhu.bd.apollo_runtime.ApolloMailTransport', transport),
                ('buhhu.integrations.apollo_sequence_stop.ApolloSequenceStop', stop),
                ('buhhu.integrations.gmail_oauth.load_gmail_credentials', SimpleNamespace(token='fictional-oauth')),
                ('buhhu.integrations.gmail_reader.GmailReader', gmail)):
            stack.enter_context(patch(target, return_value=value))
        stack.enter_context(patch.object(ApolloRuntime, '_attio_token', return_value='fictional-key'))
        stack.enter_context(patch.object(ApolloRuntime, '_outreach_transport', return_value=transport))
        stack.enter_context(patch.object(ApolloRuntime, '_attio_history_writer', return_value=writer))
        stack.enter_context(patch('buhhu.integrations.apollo_sent_readback.ApolloSentReadback.read',
                                  side_effect=lambda: deepcopy(identity)))
        stack.enter_context(running(server))
        yield SimpleNamespace(server=server, cookie=bootstrap(server), source=source,
                              counter=counter, client=client, transport=transport, executor=executor)
        network.assert_not_called()


def prepare_qualified_review(flow, service, owner):
    assert request(flow.server, path='/apollo-recipient')[0] == 403
    assert flow.source['company'] in get(flow, '/sweep-research?task_id=' + flow.source['task_id'])
    recipient_page = get(flow, '/apollo-recipient')
    changes = dict(email=E.recipient, first_name='Test', last_name='Person', reason='Owner adds recipient')
    assert click(flow, recipient_page, '/apollo-recipient-prepare', **changes)[0] == 303
    assert click(flow, recipient_page, '/apollo-recipient-prepare', **changes)[0] == 303
    draft_page = get(flow, '/apollo-outreach')
    status, headers, _ = click(flow, draft_page, '/apollo-outreach-prepare', contact_id=E.contact_id,
        subject=E.subject, body_html=E.body_html, reason='Owner requests exact draft')
    assert status == 303
    review_path = headers['Location']
    assert click(flow, draft_page, '/apollo-outreach-prepare', contact_id=E.contact_id,
        subject=E.subject, body_html=E.body_html, reason='Owner requests exact draft')[0] == 303
    page = get(flow, review_path)
    review_id = parse_qs(urlsplit(review_path).query)['id'][0]
    decision_form = next(f for f in Forms(page).forms if f['action'] == '/apollo-decision')
    person_key = next(f for f in Forms(draft_page).forms if f['action'] == '/apollo-outreach-prepare')['data']['person_sync_key']
    record = dict(review_id=review_id, review_digest=decision_form['data']['expected_digest'],
        person_sync_key=person_key, checks=dict.fromkeys(CHECKS, True),
        sources={k: ['https://evidence.invalid/fixture'] for k in CHECKS},
        valid_until=(datetime.now(timezone.utc) + timedelta(hours=2)).isoformat(),
        evidence=[dict(reference='https://evidence.invalid/fixture', note='Fictional acceptance evidence')])
    # Approved assessment producer, not an invented HTTP write or direct DB seed.
    SweepLabResearch(service).record_assessment(owner, record)
    page = get(flow, review_path)
    assert click(flow, page, '/apollo-qualification', decision='accept', reason='Owner reviewed evidence')[0] == 303
    page = get(flow, review_path)
    assert click(flow, page, '/apollo-decision', decision='approve', reason='Owner approves exact version')[0] == 303
    page = get(flow, review_path)
    assert click(flow, page, '/apollo-release', operation='grant',
        expires_at=(datetime.now(timezone.utc) + timedelta(minutes=15)).isoformat())[0] == 303
    assert flow.counter['draft'] == flow.counter['person'] == 1
    assert flow.counter['send'] == flow.counter['finish'] == flow.counter['note'] == 0
    return review_path, person_key


def test_protected_panel_reaches_qualified_approved_released_draft_without_sending(flow, service, owner):
    review_path, key = prepare_qualified_review(flow, service, owner)
    with connect(service.database_url) as conn:
        row = conn.execute('SELECT * FROM apollo_recipient_controls WHERE person_sync_key=%s', (key,)).fetchone()
        assert row['state'] == 'paused' and all(row['checks'].values()) and row['qualification_task_id']
        assert conn.execute('SELECT count(*) AS n FROM apollo_send_attempts').fetchone()['n'] == 0
    flow.client.create_company.assert_called_once()


def state_of(service, key):
    with connect(service.database_url) as conn:
        return conn.execute('SELECT state FROM apollo_recipient_controls WHERE person_sync_key=%s', (key,)).fetchone()['state']


def activation_form(page):
    return [f for f in Forms(page).forms if f['action'] == '/apollo-recipient-activate']


def test_v1_full_flow_through_protected_panel(flow, service, owner):
    review_path, key = prepare_qualified_review(flow, service, owner)
    page = get(flow, review_path)
    forms = Forms(page).forms
    # Paused stays unsendable until the owner's explicit activation.
    assert not any(('operation', 'send_once') in f['buttons'] for f in forms)
    release = next(f for f in forms if f['action'] == '/apollo-release')['data']
    status, _, _ = request(flow.server, 'POST', '/apollo-execute',
        data={k: release[k] for k in ('csrf', 'review_id', 'expected_digest')} | {'operation': 'send_once'},
        cookie=flow.cookie, origin=flow.server.origin)
    assert status == 403 and flow.counter['send'] == 0
    assert click(flow, page, '/apollo-recipient-activate', reason='Owner activates qualified recipient')[0] == 303
    assert state_of(service, key) == 'active' and flow.counter['send'] == 0
    page = get(flow, review_path)
    assert not activation_form(page)
    status, _, _ = click(flow, page, '/apollo-execute', operation='send_once')
    assert status == 303
    assert click(flow, get(flow, review_path), '/apollo-execute', operation='observe')[0] == 303
    with connect(service.database_url) as conn:
        assert conn.execute('SELECT count(*) AS n FROM apollo_review_identities').fetchone()['n'] == 1
    assert click(flow, get(flow, '/apollo-replies'), '/apollo-replies-refresh')[0] == 200
    with connect(service.database_url) as conn:
        event = conn.execute('SELECT event_key FROM inbound_messages').fetchone()['event_key']
    from urllib.parse import urlencode
    reply_path = '/apollo-reply?' + urlencode(dict(event_key=event))
    assert click(flow, get(flow, reply_path), '/apollo-reply-takeover', reason='Owner takes conversation')[0] == 303
    result = click(flow, get(flow, reply_path), '/apollo-reply-sequences')
    assert result[0] == 200
    status, headers, _ = click(flow, result[2], '/apollo-reply-finish-prepare', reason='Owner requests exact sequence finish')
    assert status == 303
    finish_path = headers['Location']
    assert click(flow, get(flow, finish_path), '/apollo-finish-execute', operation='finish_once')[0] == 303
    assert click(flow, get(flow, finish_path), '/apollo-finish-execute', operation='observe')[0] == 303
    assert 'Wszystkie notatki' in get(flow, '/apollo-crm-history')
    assert flow.counter['draft'] == flow.counter['send'] == flow.counter['finish'] == 1
    assert flow.counter['note'] >= 3
    with connect(service.database_url) as conn:
        assert conn.execute('SELECT state FROM apollo_recipient_controls').fetchone()['state'] == 'human_owned'
        assert conn.execute('SELECT count(*) AS n FROM apollo_send_attempts').fetchone()['n'] == 1


def activate_post(flow, page, **changes):
    fields = activation_form(page)[0]['data']
    return request(flow.server, 'POST', '/apollo-recipient-activate', data=dict(fields, reason='Owner activates', **changes),
                   cookie=flow.cookie, origin=flow.server.origin)


@pytest.mark.parametrize('state', ['human_owned', 'stopped'])
def test_activation_never_resumes_taken_over_or_stopped_conversation(flow, service, owner, state):
    review_path, key = prepare_qualified_review(flow, service, owner)
    form_page = get(flow, review_path)
    flow.executor.send_policy.set_state(owner, key, state=state, reason='Fixture')
    assert not activation_form(get(flow, review_path))
    assert activate_post(flow, form_page)[0] == 403
    assert state_of(service, key) == state and flow.counter['send'] == 0


@pytest.mark.parametrize('block', ['suppressed', 'expired', 'negative'])
def test_activation_requires_full_current_qualification_and_no_block(flow, service, owner, block):
    review_path, key = prepare_qualified_review(flow, service, owner)
    form_page = get(flow, review_path)
    with connect(service.database_url) as conn:
        if block == 'suppressed':
            conn.execute('UPDATE apollo_recipient_controls SET suppressed=true WHERE person_sync_key=%s', (key,))
        elif block == 'expired':
            conn.execute("UPDATE apollo_recipient_controls SET valid_until=clock_timestamp()-interval '1 hour' WHERE person_sync_key=%s", (key,))
        else:
            conn.execute("UPDATE apollo_recipient_controls SET checks=jsonb_set(checks,'{identity}','false') WHERE person_sync_key=%s", (key,))
    assert not activation_form(get(flow, review_path))
    assert activate_post(flow, form_page)[0] == 403
    assert state_of(service, key) == 'paused'


def test_activation_rejects_stale_review_and_leaves_audit_only_on_success(flow, service, owner):
    review_path, key = prepare_qualified_review(flow, service, owner)
    page = get(flow, review_path)
    assert activate_post(flow, page, expected_digest='0' * 64)[0] == 409
    assert state_of(service, key) == 'paused'
    assert activate_post(flow, page)[0] == 303
    with connect(service.database_url) as conn:
        rows = conn.execute("SELECT details FROM audit_events WHERE kind='apollo_recipient_state'").fetchall()
    assert [row['details']['state'] for row in rows] == ['active']
    assert flow.counter['send'] == 0


def test_two_people_from_same_research_and_replay_do_not_duplicate_company(flow, service):
    page = get(flow, '/apollo-recipient')
    for email in (E.recipient, 'second@company.invalid', E.recipient):
        assert click(flow, page, '/apollo-recipient-prepare', email=email,
                     first_name='Test', last_name='Person', reason='Owner adds recipient')[0] == 303
    flow.client.create_company.assert_called_once()
    assert flow.counter['person'] == 2 and flow.counter['draft'] == flow.counter['send'] == 0
    with connect(service.database_url) as conn:
        assert conn.execute('SELECT count(*) AS n FROM apollo_recipient_controls').fetchone()['n'] == 2
