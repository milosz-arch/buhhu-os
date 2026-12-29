"""Renderer action contract, honest wording and escaping. No database or server."""
import re
from html.parser import HTMLParser

import pytest

from buhhu.bd.apollo_workspace_view import TEXT, render_apollo_review
from buhhu.bd.service import CHECKS

ACTIVE = dict(active=True, revoked=False, expires_at='2026-10-30T12:00:00+00:00')
REVOKED = dict(active=False, revoked=True, expires_at='2026-10-30T12:00:00+00:00')
EXPIRED = dict(active=False, revoked=False, expires_at='2026-10-29T12:00:00+00:00')
ELIGIBLE = dict(eligible=True, reason='eligible', send_authorized=False)
BLOCKED = dict(eligible=False, reason='suppressed', send_authorized=False)
FIELDS = {'/apollo-decision': {'csrf', 'review_id', 'expected_digest', 'reason', 'decision'},
          '/apollo-release': {'csrf', 'review_id', 'expected_digest', 'expires_at', 'operation'},
          '/apollo-execute': {'csrf', 'review_id', 'expected_digest', 'operation'},
          '/apollo-qualification': {'csrf', 'review_id', 'task_id', 'task_version', 'expected_digest',
                                    'assessment_fingerprint', 'reason', 'decision'}}


def review(decision='approve', **expectation):
    values = dict(user_id='1' * 24, email_account_id='2' * 24, contact_id='3' * 24, sender='founder@buhhu.invalid',
                  recipient='buyer@company.invalid', subject='Fictional proposal', body_html='<p>Exact body</p>',
                  tracking_enabled=False, click_tracking_enabled=None, open_tracking_enabled=None)
    values.update(expectation)
    return dict(review_id='00000000-0000-4000-8000-000000000001', digest='a' * 64, decision=decision,
                snapshot=dict(apollo_message_id='4' * 24, expectation=values))


def assessment(*, acceptable=True, check=True):
    checks = {key: check for key in CHECKS}
    return dict(task_id='00000000-0000-4000-8000-000000000009', task_version=3, fingerprint='f' * 64, checks=checks,
                sources={key: ['https://source.invalid/' + key] for key in CHECKS},
                evidence=[dict(reference='https://source.invalid/identity', note='Fixture note', captured_at='2026-10-30T08:00:00+00:00')],
                valid_until='2026-10-31T12:00:00+00:00', acceptable=acceptable, held=False)


class Forms(HTMLParser):
    def __init__(self):
        super().__init__()
        self.forms = []
        self.current = None
    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'form':
            self.current = dict(action=attrs['action'], method=attrs['method'], fields=set(), values={}, buttons=[])
            self.forms.append(self.current)
        elif self.current is not None and tag in ('input', 'textarea'):
            self.current['fields'].add(attrs['name'])
            self.current['values'][attrs['name']] = attrs.get('value')
        elif self.current is not None and tag == 'button':
            self.current['fields'].add(attrs['name'])
            self.current['buttons'].append(attrs['value'])
    def handle_endtag(self, tag):
        if tag == 'form':
            self.current = None


def parsed(html):
    forms = Forms()
    forms.feed(html)
    return forms.forms


def actions(html):
    """{action path: sorted button values}, proving the exact offered action set."""
    return {form['action']: sorted(form['buttons']) for form in parsed(html)}


def render(item=None, **kwargs):
    kwargs.setdefault('execution_enabled', True)
    return render_apollo_review(item or review(), 'csrf-token', **kwargs)


@pytest.mark.parametrize('decision,expected', [
    (None, {'/apollo-decision': ['approve', 'changes_requested', 'reject']}),
    ('reject', {}),
    ('changes_requested', {}),
])
def test_decision_states_offer_exact_actions(decision, expected):
    assert actions(render(review(decision))) == expected


@pytest.mark.parametrize('grant,status,expected', [
    (None, ELIGIBLE, {'/apollo-release': ['grant']}),
    (ACTIVE, ELIGIBLE, {'/apollo-release': ['revoke'], '/apollo-execute': ['send_once']}),
    (ACTIVE, BLOCKED, {'/apollo-release': ['revoke']}),
    (ACTIVE, None, {'/apollo-release': ['revoke'], '/apollo-execute': ['send_once']}),
    (REVOKED, ELIGIBLE, {}),
    (EXPIRED, ELIGIBLE, {}),
])
def test_grant_and_eligibility_states_offer_exact_actions(grant, status, expected):
    assert actions(render(grant=grant, recipient_status=status)) == expected


@pytest.mark.parametrize('state,expected', [
    ('attempting', ['observe']), ('uncertain', ['observe']), ('accepted', ['observe']),
    ('held', None), ('failed', None), ('completed', None),
])
def test_existing_attempt_never_offers_send_or_release(state, expected):
    html = render(attempt=dict(status=state), grant=ACTIVE, recipient_status=ELIGIBLE)
    assert actions(html) == ({'/apollo-execute': expected} if expected else {})
    assert 'value="send_once"' not in html and TEXT['pl']['attempt_exists'] in html


@pytest.mark.parametrize('identity,expected', [
    ('not_observed', {'/apollo-execute': ['observe']}), ('identity_observed', {}), ('not_configured', {}),
])
def test_completed_attempt_identity_states(identity, expected):
    html = render(attempt=dict(status='completed', identity_context=dict(status=identity)), grant=ACTIVE)
    assert actions(html) == expected
    assert TEXT['pl']['identity_states'][identity] in html
    assert 'value="send_once"' not in html


def test_send_disabled_or_execution_off_hides_send():
    assert '/apollo-execute' not in actions(render(grant=ACTIVE, send_enabled=False))
    off = render(grant=ACTIVE, execution_enabled=False)
    assert '/apollo-execute' not in actions(off) and TEXT['pl']['execution_disabled'] in off


@pytest.mark.parametrize('kwargs', [
    dict(decision=None),
    dict(decision='approve'),
    dict(decision='approve', grant=ACTIVE, recipient_status=ELIGIBLE),
])
def test_forms_keep_frozen_post_contract(kwargs):
    decision = kwargs.pop('decision')
    context = dict(items=[assessment()], has_more=False)
    forms = parsed(render(review(decision), qualification_context=context, **kwargs))
    assert forms
    for form in forms:
        assert form['method'] == 'post' and form['action'] in FIELDS and '?' not in form['action']
        assert form['fields'] == FIELDS[form['action']]
        assert form['values']['csrf'] == 'csrf-token'


def test_links_do_not_add_parameters_the_server_rejects():
    html = render(queue_items=[review()])
    assert '?lang=' not in html and '&amp;lang=' not in html
    assert 'href="/apollo-review?id=00000000-0000-4000-8000-000000000001"' in html
    assert 'href="/apollo-reviews"' in html and 'href="/apollo-replies"' in html


def test_assessment_states():
    html = render(qualification_context=dict(items=[assessment()], has_more=True))
    assert actions(html)['/apollo-qualification'] == ['accept', 'reject']
    assert 'https://source.invalid/identity' in html and '2026-10-30T08:00:00+00:00' in html
    assert TEXT['pl']['has_more_assessments'] in html
    incomplete = render(qualification_context=dict(items=[assessment(acceptable=False, check=None)], has_more=False))
    assert actions(incomplete)['/apollo-qualification'] == ['reject']
    assert TEXT['pl']['assessment_invalid'] in incomplete and TEXT['pl']['check_none'] in incomplete
    negative = render(qualification_context=dict(items=[assessment(acceptable=False, check=False)], has_more=False))
    assert TEXT['pl']['check_false'] in negative
    empty = render(qualification_context=dict(items=[], has_more=False))
    assert TEXT['pl']['no_assessments'] in empty


def test_held_assessment_has_no_form_and_balanced_markup():
    held = dict(task_id='00000000-0000-4000-8000-000000000009', held=True, acceptable=False)
    html = render(qualification_context=dict(items=[held, held], has_more=False))
    assert '/apollo-qualification' not in actions(html)
    assert html.count(TEXT['pl']['assessment_held']) == 2
    for tag in ('div', 'section', 'aside', 'article', 'form'):
        assert len(re.findall(f'<{tag}[ >]', html)) == html.count(f'</{tag}>')


@pytest.mark.parametrize('lang', ['pl', 'en'])
def test_honest_wording_in_both_languages(lang):
    t = TEXT[lang]
    html = render(attempt=dict(status='completed'), grant=ACTIVE, lang=lang)
    assert t['provider_status_note'] in html and t['grant_notice'] in html
    assert f'lang="{lang}"' in html
    assert t['attempt_states']['uncertain'] in render(attempt=dict(status='uncertain'), lang=lang)


def test_english_screen_has_no_polish_interface_text():
    html = render(review(None), attempt=dict(status='completed', identity_context=dict(status='not_observed')), grant=ACTIVE,
                  recipient_status=BLOCKED, qualification_context=dict(items=[assessment()], has_more=True), lang='en')
    body = html[html.index('<body>'):]
    for polish in ('Zatwierd', 'Odrzu', 'Zgoda', 'Próba', 'wysyłk', 'Uzasadnienie', 'Powiązanie', 'Status odbiorcy', 'zapis:', 'Tożsamość', 'Ocena'):
        assert polish not in body
    assert set(TEXT['pl']) == set(TEXT['en'])


def test_email_content_is_not_translated_and_hostile_text_is_escaped():
    attack = '"><script>alert(1)</script><img src=x onerror=alert(2)>'
    item = review(None, subject=attack, body_html=attack, recipient='a@company.invalid')
    item['review_id'] = attack
    item['digest'] = attack
    context = assessment()
    context['evidence'] = [dict(reference=attack, note=attack, captured_at=attack)]
    context['sources'] = {key: [attack] for key in CHECKS}
    context['fingerprint'] = attack
    context['valid_until'] = attack
    html = render_apollo_review(item, attack, recipient_status=dict(eligible=False, reason=attack),
                                qualification_context=dict(items=[context], has_more=False), lang='en', queue_items=[item])
    assert '<script>' not in html and '<img' not in html and 'onerror=alert(2)>' not in html.replace('&gt;', '')
    assert TEXT['en']['recipient_unknown'] in html
    for form in parsed(html):
        assert form['values']['csrf'] == attack


def test_long_body_and_full_digest_are_not_truncated():
    body = 'x' * 200_000
    html = render(review(None, body_html=body))
    assert body in html and 'a' * 64 in html


def test_empty_optional_context_renders():
    html = render_apollo_review(review(None), 'csrf-token')
    assert TEXT['pl']['no_attempt'] in html and '/apollo-reviews' in html
