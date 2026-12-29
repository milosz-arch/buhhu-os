"""Pure renderer tests, no database: exact forms, fields, buttons, escaping and markup."""
from html.parser import HTMLParser

import pytest

from buhhu.bd import apollo_operations_view as view

VOID = {'meta', 'input', 'br', 'hr', 'img', 'link'}
EVIL = '<script>alert(1)</script>"\'><img src=x>'


class Page(HTMLParser):
    def __init__(self, html):
        super().__init__(convert_charrefs=True)
        self.forms, self.stack, self.links, self.current = [], [], [], None
        self.text = []
        self.feed(html)
        assert not self.stack, f'unclosed: {self.stack}'

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag not in VOID:
            self.stack.append(tag)
        if tag == 'form':
            self.current = dict(action=attrs['action'], method=attrs['method'], fields={}, buttons=[])
            self.forms.append(self.current)
        elif tag == 'a':
            self.links.append(attrs['href'])
        elif self.current is not None and tag == 'input':
            self.current['fields'][attrs['name']] = attrs.get('value')
        elif self.current is not None and tag in ('textarea', 'select'):
            self.current['fields'][attrs['name']] = None
        elif self.current is not None and tag == 'button':
            self.current['buttons'].append((attrs.get('name'), attrs.get('value')))

    def handle_endtag(self, tag):
        assert self.stack and self.stack[-1] == tag, f'{tag} closes {self.stack[-3:]}'
        self.stack.pop()
        if tag == 'form':
            self.current = None

    def handle_data(self, data):
        if self.stack and self.stack[-1] not in ('style', 'title'):
            self.text.append(data)

    @property
    def visible(self):
        return ' '.join(self.text)


def shape(html):
    return [(f['action'], set(f['fields']), f['buttons']) for f in Page(html).forms]


def preview(**changes):
    base = dict(proposal=dict(event_key='e1', route=dict(status='candidate')), fingerprint='f' * 64, available=False,
                message=dict(sender='a@company.invalid', subject='Temat', body='Treść'))
    return dict(base, **changes)


def finish(**changes):
    base = dict(target=dict(account_email='a@company.invalid', contact_email='b@company.invalid', contact_id='c', sequence_id='s', reason='r'),
                status='prepared', target_sha256='t' * 64, read_incomplete=False, observation=None, request_key='k', can_request=True)
    return dict(base, **changes)


def research(**changes):
    claim = dict(text='Fakt', source_ids=['s1'])
    return dict(dict(company='Firma', research_date='2026-10-30', domain='firma.invalid', classification='fit', priority_score=7, rubric='r',
        internal_ta_status='brak', lead_types=['x'], headquarters=None, funding_stage=None, funding_amount=None, funding_date=None,
        engineering_headcount=None, velocity_status='v', next_action=None, verified_facts=[claim], counterevidence=[], inferences=[],
        technical_roles=[dict(title='Dev', location=None, url='https://firma.invalid/job')], gaps=['luka'],
        sources=[dict(id='s1', publisher='p', source_class=1, url='https://firma.invalid/x', caveat=None)]), **changes)


TAKEOVER = ('/apollo-reply-takeover', {'csrf', 'event_key', 'expected_fingerprint', 'reason'}, [(None, None)])
SEQUENCES = ('/apollo-reply-sequences', {'csrf', 'event_key', 'expected_fingerprint'}, [(None, None)])


@pytest.mark.parametrize('changes,expected', [
    (dict(), []),
    (dict(available=True), [TAKEOVER]),
    (dict(decision_recorded=True, local_state='human_owned'), [SEQUENCES]),
    (dict(decision_recorded=True, local_state='paused'), []),
    (dict(decision_recorded=True, local_state='human_owned', proposal=dict(event_key='e1', route=dict(status='held', reason='identity_index_limit'))), []),
])
def test_reply_actions(changes, expected):
    html = view.render_apollo_reply(preview(**changes), 'token')
    assert shape(html) == expected
    assert 'nie uwierzytelnia nadawcy' in html and 'nie potwierdza zatrzymania sekwencji' in html


@pytest.mark.parametrize('status,text', [('created', 'została dopisana'), ('not_recorded', 'nie została jeszcze'), ('attempting', 'nie ponawiamy'),
    ('uncertain', 'nie ponawiamy'), ('not_dispatched', 'Historia CRM'), ('other', 'Nie można potwierdzić')])
def test_reply_crm_history_messages(status, text):
    assert text in view.render_apollo_reply(preview(crm_history=dict(status=status)), 'token')


def test_reply_content_is_escaped_and_never_linked():
    html = view.render_apollo_reply(preview(message=dict(sender=EVIL, subject=EVIL, body=EVIL + ' https://evil.invalid')), 'token')
    page = Page(html)
    assert '<script>alert' not in html and '<img src=x' not in html
    assert not [link for link in page.links if 'evil' in link]
    assert 'https://evil.invalid' in page.visible


def test_sequences_exact_forms_and_empty_state():
    context = dict(event_key='e 1', reply_fingerprint='f' * 64, contact_email='b@company.invalid', sequence_ids=['s1', 's2'])
    assert shape(view.render_reply_sequences(context, 'token')) == [
        ('/apollo-reply-finish-prepare', {'csrf', 'event_key', 'expected_fingerprint', 'sequence_id', 'reason'}, [(None, None)])] * 2
    empty = view.render_reply_sequences(dict(context, sequence_ids=[]), 'token')
    assert shape(empty) == [] and 'Nie tworzymy ani nie zgadujemy' in empty


FINISH_FIELDS = {'csrf', 'request_key', 'expected_target_sha256'}


@pytest.mark.parametrize('changes,operation,text', [
    (dict(), 'finish_once', 'nie gwarantuje cofnięcia'),
    (dict(not_dispatched_code='apollo_x'), 'finish_once', 'możesz spróbować ponownie'),
    (dict(can_request=False, status='uncertain', uncertain_code='apollo_y'), 'observe', 'Nie ponawiamy go automatycznie'),
    (dict(can_request=False, status='finished'), 'observe', 'Nie ponawiamy go automatycznie'),
])
def test_finish_shows_exactly_one_operation(changes, operation, text):
    html = view.render_apollo_finish(finish(**changes), 'token')
    assert shape(html) == [('/apollo-finish-execute', FINISH_FIELDS, [('operation', operation)])] and text in html


def test_finish_closed_task_has_no_action_and_shows_observation_escaped():
    html = view.render_apollo_finish(finish(can_request=False, observation={'x': EVIL}, read_incomplete=True), 'token')
    assert shape(html) == [] and 'Nowa operacja jest zablokowana' in html and 'Poprzedni odczyt' in html
    assert '<script>alert' not in html


def test_refresh_is_read_only_summary():
    result = dict(threads_checked=2, fetched=1, inserted=1, duplicates=0, held=0, identities_acquired=1, identities_held=['apollo_x', 'apollo_x'],
                  thread_errors=[EVIL], more_threads=True, more_messages=False)
    html = view.render_reply_refresh(result)
    assert shape(html) == [] and 'Nic nie wysłano' in html and 'kilka minut' in html and 'ograniczony limitem' in html
    assert '<script>alert' not in html


CRM = dict(title=EVIL, status='not_dispatched', error_code='code', can_write=True, kind='reply', source='s', target_sha256='t' * 64)


@pytest.mark.parametrize('history,forms,text', [
    (dict(configured=False, items=[]), 0, 'nie jest skonfigurowana'),
    (dict(configured=True, items=[]), 0, 'Wszystkie notatki są zapisane'),
    (dict(configured=True, items=[CRM]), 1, 'można bezpiecznie ponowić'),
    (dict(configured=True, items=[dict(CRM, status='uncertain', can_write=False)]), 0, 'nie ponawiamy'),
])
def test_crm_history_states(history, forms, text):
    html = view.render_crm_history(history, 'token')
    assert shape(html) == [('/apollo-crm-history', {'csrf', 'kind', 'source', 'expected_target_sha256'}, [(None, None)])] * forms
    assert text in html and '<script>alert' not in html


def test_sweep_list_states_and_detail_never_link_sources():
    item = dict(task_id='t 1', company=EVIL, domain='firma.invalid', classification='fit', priority_score=None, research_date='2026-10-30')
    listed = view.render_sweep_list(dict(items=[item, dict(task_id='t2', held=True)], has_more=True))
    assert shape(listed) == [] and 'Nie jest zgodą na kontakt' in listed and 'niespójny zapis' in listed and '<script>alert' not in listed
    assert 'Brak zapisanego researchu' in view.render_sweep_list(dict(items=[], has_more=False))
    detail = view.render_sweep_detail(dict(research=research(company=EVIL)))
    page = Page(detail)
    assert shape(detail) == [] and 'Nie jest zgodą na kontakt' in detail and 'https://firma.invalid/x' in page.visible
    assert not [link for link in page.links if 'firma.invalid' in link] and '<script>alert' not in detail


def test_lists_keep_links_and_refresh_only_when_available():
    pending = dict(items=[dict(review_id='r 1', snapshot=dict(expectation=dict(recipient=EVIL, subject='s')))], has_more=True)
    queue = view.render_review_queue(pending)
    assert '/apollo-review?id=r+1' in Page(queue).links and '<script>alert' not in queue and 'Przegląd nie uruchamia wysyłki' in queue
    assert 'Brak draftów' in view.render_review_queue(dict(items=[], has_more=False))
    inbox = dict(items=[dict(event_key='e 1', recorded_at='2026')], has_more=False)
    assert shape(view.render_reply_list(inbox, 'token')) == []
    assert shape(view.render_reply_list(inbox, 'token', can_refresh=True)) == [('/apollo-replies-refresh', {'csrf'}, [(None, None)])]
    finishes = view.render_finish_list(dict(items=[dict(request_key='k 1', contact_email='b', status='prepared')], has_more=False))
    assert '/apollo-finish?request_key=k+1' in Page(finishes).links


def test_new_draft_and_recipient_forms_are_exact():
    recipients = dict(items=[dict(person_sync_key=EVIL, recipient='b@company.invalid', state='paused')], has_more=False)
    html = view.render_outreach_form(recipients, 'token')
    assert shape(html) == [('/apollo-outreach-prepare', {'csrf', 'retry', 'person_sync_key', 'contact_id', 'subject', 'body_html', 'reason'}, [(None, None)])]
    assert Page(html).forms[0]['fields']['retry'] == '0' and '<script>alert' not in html
    assert shape(view.render_outreach_form(dict(items=[], has_more=False), 'token')) == []
    sources = dict(items=[dict(task_id='t', company='F', domain='f.invalid'), dict(task_id='h', held=True)], has_more=False)
    assert shape(view.render_recipient_form(sources, 'token')) == [('/apollo-recipient-prepare', {'csrf', 'source_task_id', 'email', 'first_name', 'last_name', 'reason'}, [(None, None)])]
    assert shape(view.render_recipient_form(dict(items=[dict(task_id='h', held=True)], has_more=False), 'token')) == []


@pytest.mark.parametrize('status,allowed,forms', [('not_dispatched', True, 1), ('not_dispatched', False, 0), ('uncertain', False, 0), ('attempting', False, 0)])
def test_draft_result_retries_only_when_allowed(status, allowed, forms):
    form = dict(person_sync_key='p', contact_id='c', subject=EVIL, body_html=EVIL, reason='r')
    html = view.render_outreach_result(dict(status=status, retry_allowed=allowed), form, 'token')
    assert len(Page(html).forms) == forms and 'Nic nie wysłano' in html and '<script>alert' not in html
    if forms:
        fields = Page(html).forms[0]['fields']
        assert fields['retry'] == '1' and fields['subject'] == EVIL and fields['body_html'] == EVIL


def test_recipient_result_offers_only_read():
    result = dict(stage='person', status='uncertain', company_sync_key='ck', person_sync_key='pk')
    html = view.render_recipient_result(result, 'token')
    assert shape(html) == [('/apollo-recipient-reconcile', {'csrf', 'request_key'}, [(None, None)])]
    assert Page(html).forms[0]['fields']['request_key'] == 'pk' and 'tylko odczyt' in html
    assert 'Niczego nie zapisano' in view.render_recipient_reconcile(dict(status='linked'))


def test_shared_shell_marks_current_page_and_uses_no_script_or_external_assets():
    html = view.render_open_cases(dict(items=[], limit=100, has_more=False, scan_truncated=False, replies_checked=True))
    assert 'href="/apollo-cases" aria-current="page"' in html and html.count('aria-current="page"') == 1
    assert '<script' not in html and 'https://' not in html and 'http://' not in html.replace('http://www.w3.org', '')
