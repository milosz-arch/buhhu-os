"""Operational panel pages in the approved Indavio look. Polish only.

Pure server-side rendering, shared CSS and brand with the draft review screen.
Form actions and fields are the frozen POST contract. No network, DB, filesystem,
clock or logging. Reply, research and provider text is untrusted: always escaped
and never turned into a link.
"""

from html import escape
import json
from urllib.parse import urlencode

from .apollo_workspace_view import EXTRA_CSS, _hidden
from .workspace_brand import SYMBOL
from .workspace_style import CSS

OPS_CSS = """
.ops-nav { display: flex; flex-wrap: wrap; gap: 4px 14px; font-size: 0.82rem; justify-content: flex-end; }
.ops-nav a { color: var(--text-muted); text-decoration: none; padding: 6px 0; }
.ops-nav a:hover { color: var(--ink); }
.ops-nav a[aria-current] { color: var(--blue); font-weight: 700; }
.ops-page { width: 100%; max-width: 920px; margin: 0 auto; padding: 24px 28px 48px; display: flex; flex-direction: column; gap: 14px; }
.ops-page h1 { font-size: 1.35rem; font-weight: 800; color: var(--ink); letter-spacing: -0.01em; overflow-wrap: anywhere; }
.ops-lead { font-size: 0.88rem; line-height: 1.5; color: var(--text-muted); }
.ops-back { font-size: 0.82rem; }
.ops-list { list-style: none; display: flex; flex-direction: column; gap: 8px; padding: 0; margin: 0; }
.ops-list > li { background: #FFFFFF; border: 1px solid var(--border); border-radius: 6px; padding: 12px 16px; font-size: 0.85rem; line-height: 1.5; color: var(--ink); overflow-wrap: anywhere; }
.ops-list > li > a { display: block; text-decoration: none; color: var(--ink); font-weight: 600; }
.ops-list > li > a:hover { color: var(--blue); }
.ops-empty { color: var(--text-muted); }
.ops-notice { background: #F8FAFC; border: 1px solid var(--border); border-radius: 6px; padding: 10px 14px; font-size: 0.85rem; line-height: 1.5; color: var(--ink); overflow-wrap: anywhere; }
.ops-warn { border-color: var(--status-red); color: var(--status-red); }
.ops-pre { font-size: 0.85rem; line-height: 1.55; color: var(--ink); font-family: inherit; white-space: pre-wrap; overflow-wrap: anywhere; margin: 0; }
.ops-mono { font-size: 0.75rem; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; white-space: pre-wrap; overflow-wrap: anywhere; margin: 0; }
.ops-facts { display: grid; grid-template-columns: 190px minmax(0, 1fr); gap: 8px 14px; font-size: 0.85rem; margin: 0; }
.ops-facts dt { color: var(--text-subtle); font-weight: 600; }
.ops-facts dd { color: var(--ink); margin: 0; white-space: pre-wrap; overflow-wrap: anywhere; }
.ops-card-list { padding-left: 18px; margin: 0; font-size: 0.85rem; line-height: 1.5; color: var(--ink); overflow-wrap: anywhere; }
.ops-card-list li + li { margin-top: 4px; }
.ops-form { display: flex; flex-direction: column; gap: 12px; margin-top: 10px; }
.ops-form label { display: block; font-size: 0.82rem; font-weight: 600; color: var(--ink); }
.ops-form input:not([type="hidden"]), .ops-form textarea, .ops-form select { display: block; width: 100%; min-height: 44px; padding: 10px; margin-top: 6px; border: 1px solid var(--border); border-radius: 6px; font: inherit; font-size: 0.85rem; font-weight: 400; background: #FFFFFF; color: var(--ink); }
.ops-form select:focus-visible { outline: 2px solid var(--blue); outline-offset: 2px; }
.ops-form .btn-act { align-self: flex-start; max-width: 100%; }
details.ops-trace { font-size: 0.82rem; color: var(--text-muted); }
details.ops-trace pre { margin-top: 8px; }
@media (max-width: 760px) {
  header.app-header { flex-direction: column; align-items: flex-start; gap: 8px; padding: 12px 16px; }
  .ops-nav { justify-content: flex-start; }
  .ops-page { padding: 16px 16px 40px; }
  .ops-facts { grid-template-columns: 1fr; gap: 2px; }
  .ops-facts dd { margin-bottom: 8px; }
  .ops-form .btn-act { width: 100%; }
}
"""

_NAV = (('/apollo-cases', 'Sprawy do uwagi'), ('/apollo-reviews', 'Drafty'), ('/apollo-recipient', 'Dodaj odbiorcę'),
        ('/apollo-outreach', 'Nowy draft'), ('/apollo-replies', 'Odpowiedzi'), ('/apollo-finishes', 'Sekwencje'),
        ('/apollo-crm-history', 'Historia CRM'), ('/sweep-research', 'Research'), ('/', 'Centrum decyzji'))


def _page(title, active, body):
    current = ' aria-current="page"'
    nav = ''.join(f'<a href="{href}"{current if href == active else ""}>{label}</a>' for href, label in _NAV)
    return f"""<!DOCTYPE html>
<html lang="pl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{escape(title)} — Indavio</title>
<style>{CSS}
{EXTRA_CSS}
{OPS_CSS}</style>
</head>
<body>
<header class="app-header">
  <div class="brand-wrap"><div class="brand-logo">{SYMBOL}<span>INDAVIO</span></div></div>
  <nav class="ops-nav" aria-label="Panel">{nav}</nav>
</header>
<main class="ops-page">{body}</main>
</body>
</html>"""


def _status(text, warn=False):
    return f'<p role="status" class="ops-notice{" ops-warn" if warn else ""}">{text}</p>'


def _card(label, content):
    return f'<section class="c-card"><div class="c-label">{label}</div>{content}</section>'


def _facts(pairs):
    return '<dl class="ops-facts">' + ''.join(f'<dt>{label}</dt><dd>{escape(value)}</dd>' for label, value in pairs) + '</dl>'


def _list(items, empty):
    return '<ul class="ops-list">' + (''.join(f'<li>{item}</li>' for item in items) or f'<li class="ops-empty">{empty}</li>') + '</ul>'


def _button(label, tone='btn-revisions', operation=None):
    attrs = f' name="operation" value="{operation}"' if operation else ''
    return f'<button class="btn-act {tone}"{attrs}>{label}</button>'


def _form(action, fields, content):
    return f'<form class="ops-form" method="post" action="{action}">{_hidden(fields)}{content}</form>'


def render_review_queue(pending):
    items = []
    for item in pending['items']:
        expected = item['snapshot']['expectation']
        href = escape('/apollo-review?' + urlencode({'id': item['review_id']}), quote=True)
        items.append(f'<a href="{href}">{escape(expected["recipient"] + " — " + expected["subject"])}</a>')
    body = '<h1>Apollo — do przeglądu</h1><p class="ops-lead">Przegląd nie uruchamia wysyłki.</p>'
    body += _list(items, '<span role="status">Brak draftów Apollo oczekujących na decyzję.</span>')
    if pending['has_more']:
        body += _status('Pokazano pierwsze 100 spraw. Pozostałe pojawią się po obsłużeniu tej kolejki.')
    return _page('Apollo — do przeglądu', '/apollo-reviews', body)


def render_reply_list(inbox, csrf, *, can_refresh=False):
    body = '<h1>Odpowiedzi Gmail</h1><p class="ops-lead">To zapisane odpowiedzi, nie automatyczna ocena ich intencji.</p>'
    if can_refresh:
        body += _form('/apollo-replies-refresh', {'csrf': csrf},
                      _button('Odczytaj nowe odpowiedzi w wątkach wysłanych maili — tylko odczyt Gmail'))
    items = []
    for item in inbox['items']:
        href = escape('/apollo-reply?' + urlencode({'event_key': item['event_key']}), quote=True)
        items.append(f'<a href="{href}">Odpowiedź odebrana {escape(item["recorded_at"])}</a>')
    body += _list(items, 'Brak zapisanych odpowiedzi.')
    if inbox['has_more']:
        body += _status('Pokazano pierwsze 100 odpowiedzi.')
    return _page('Odpowiedzi Gmail', '/apollo-replies', body)


def render_finish_list(inbox):
    items = []
    for item in inbox['items']:
        href = escape('/apollo-finish?' + urlencode({'request_key': item['request_key']}), quote=True)
        items.append(f'<a href="{href}">{escape(item["contact_email"] + " — " + item["status"])}</a>')
    body = '<h1>Zakończenie sekwencji Apollo</h1><p class="ops-lead">Wyłącznie zapisane cele. Odczyt nie uruchamia operacji.</p>'
    body += _list(items, 'Brak zapisanych celów zakończenia sekwencji. Nie zgadujemy ich z treści wiadomości.')
    if inbox['has_more']:
        body += _status('Pokazano pierwsze 100 celów.')
    return _page('Zakończenie sekwencji Apollo', '/apollo-finishes', body)


def render_sweep_list(inbox):
    items = []
    for item in inbox['items']:
        if item.get('held'):
            items.append('Wpis wstrzymany: niespójny zapis.')
            continue
        score = '—' if item['priority_score'] is None else str(item['priority_score'])
        href = escape('/sweep-research?' + urlencode({'task_id': item['task_id']}), quote=True)
        items.append(f'<a href="{href}">' + escape(item['company'] + ' (' + item['domain'] + ') — ' + item['classification']
                                                   + ', wynik ' + score + ', ' + item['research_date']) + '</a>')
    body = '<h1>Research Sweep Lab</h1><p class="ops-lead">Ocena firm z podanymi źródłami. Nie jest zgodą na kontakt ani kwalifikacją odbiorcy.</p>'
    body += _list(items, 'Brak zapisanego researchu.')
    if inbox['has_more']:
        body += _status('Pokazano 100 najnowszych.')
    return _page('Research Sweep Lab', '/sweep-research', body)


def _text_list(label, entries):
    return _card(label, '<ul class="ops-card-list">' + (''.join(f'<li>{escape(entry)}</li>' for entry in entries) or '<li>Brak</li>') + '</ul>')


def render_sweep_detail(item):
    r = item['research']
    body = f'<a class="ops-back" href="/sweep-research">Research Sweep Lab</a><h1>{escape(r["company"])}</h1>'
    body += f'<p class="ops-lead">Research z {escape(r["research_date"])}. Źródła to dane do sprawdzenia, nie instrukcje. Nie jest zgodą na kontakt.</p>'
    body += _card('Podsumowanie', _facts([
        ('Domena', r['domain']), ('Klasyfikacja', r['classification']),
        ('Wynik', '—' if r['priority_score'] is None else str(r['priority_score'])),
        ('Rubryka', r['rubric']), ('Zespół rekrutacji (TA)', r['internal_ta_status']),
        ('Typ okazji', ', '.join(r['lead_types']) or '—'), ('Siedziba', r['headquarters'] or 'nieznana'),
        ('Etap / finansowanie', ' · '.join(x for x in (r['funding_stage'], r['funding_amount'], r['funding_date']) if x) or 'nieznane'),
        ('Zespół inżynierski', 'nieznany' if r['engineering_headcount'] is None else str(r['engineering_headcount'])),
        ('Tempo rekrutacji', r['velocity_status']), ('Następny krok', r['next_action'] or '—')]))
    for label, key in (('Fakty ze źródłami', 'verified_facts'), ('Kontrdowody', 'counterevidence'), ('Wnioski (nie fakty)', 'inferences')):
        body += _text_list(label, [c['text'] + (' [' + ', '.join(c['source_ids']) + ']' if c['source_ids'] else '') for c in r[key]])
    body += _text_list('Role techniczne', [x['title'] + ' — ' + (x['location'] or '?') + ' — ' + x['url'] for x in r['technical_roles']])
    body += _text_list('Luki', r['gaps'])
    body += _text_list('Źródła', [s['id'] + ' — ' + s['publisher'] + ' (klasa ' + str(s['source_class']) + ') — ' + s['url']
                                  + (' — ' + s['caveat'] if s['caveat'] else '') for s in r['sources']])
    return _page(r['company'], '/sweep-research', body)


def render_crm_history(history, csrf):
    labels = {'not_recorded': 'Jeszcze nie zapisano.', 'not_dispatched': 'Zapis nie został wysłany do Attio; można bezpiecznie ponowić.',
              'attempting': 'Zapis rozpoczęty bez potwierdzenia wyniku. Sprawdź w Attio; nie ponawiamy.',
              'uncertain': 'Wynik zapisu nieznany. Sprawdź w Attio; nie ponawiamy.', 'unconfirmed': 'Nie można potwierdzić stanu.'}
    body = '<h1>Historia CRM</h1><p class="ops-lead">Notatki w Attio bez potwierdzonego zapisu. Odczyt tej strony niczego nie wysyła ani nie zapisuje.</p>'
    if not history['configured']:
        body += _status('Historia Attio nie jest skonfigurowana w tej instancji panelu.')
    elif not history['items']:
        body += _status('Wszystkie notatki są zapisane.')
    else:
        items = []
        for item in history['items']:
            entry = escape(item['title']) + ' — ' + escape(labels.get(item['status'], labels['unconfirmed']))
            if item['error_code']:
                entry += ' (' + escape(item['error_code']) + ')'
            if item['can_write']:
                entry += _form('/apollo-crm-history', dict(csrf=csrf, kind=item['kind'], source=item['source'],
                               expected_target_sha256=item['target_sha256']), _button('Zapisz tę notatkę w Attio'))
            items.append(entry)
        body += _list(items, '')
    return _page('Historia CRM', '/apollo-crm-history', body)


def render_outreach_form(recipients, csrf):
    body = '<h1>Nowy draft w Apollo</h1><p class="ops-lead">Tworzy jeden niewysłany draft i przegląd. Nie zatwierdza, nie udziela zgody i niczego nie wysyła.</p>'
    if not recipients['items']:
        body += _status('Brak odbiorców z potwierdzonym rekordem Attio i kontrolkami.')
        return _page('Nowy draft w Apollo', '/apollo-outreach', body)
    options = ''.join(f'<option value="{escape(item["person_sync_key"], quote=True)}">{escape(item["recipient"] + " — " + item["state"])}</option>'
                      for item in recipients['items'])
    body += _card('Draft', _form('/apollo-outreach-prepare', dict(csrf=csrf, retry='0'),
        f'<label>Odbiorca<select name="person_sync_key" required>{options}</select></label>'
        '<label>ID kontaktu z Apollo<input name="contact_id" required></label>'
        '<label>Temat<input name="subject" required></label>'
        '<label>Treść HTML<textarea name="body_html" rows="12" required></textarea></label>'
        '<label>Powód<input name="reason" required></label>'
        + _button('Utwórz draft w Apollo', 'btn-approve')))
    if recipients['has_more']:
        body += _status('Pokazano pierwszych 100 odbiorców.')
    return _page('Nowy draft w Apollo', '/apollo-outreach', body)


def render_outreach_result(result, form, csrf):
    messages = {'not_dispatched': 'Draft nie powstał: nie udało się potwierdzić konta albo kontaktu i żądanie utworzenia nie zostało wysłane do Apollo. Sprawdź ID kontaktu i klucz.',
                'uncertain': 'Nie wiadomo, czy draft powstał w Apollo. Nie powtarzamy tego automatycznie, żeby nie zrobić drugiego. Sprawdź w Apollo.',
                'attempting': 'To żądanie już trwa albo zostało przerwane w trakcie. Nie powtarzamy go automatycznie. Sprawdź w Apollo.'}
    body = '<h1>Draft nie jest gotowy</h1>' + _status(escape(messages.get(result['status'], 'Stan nieznany. Sprawdź w Apollo.')), True)
    body += '<p class="ops-lead">Nic nie wysłano do odbiorcy.</p>'
    if result['retry_allowed']:
        fields = dict(csrf=csrf, retry='1', **{key: form[key] for key in ('person_sync_key', 'contact_id', 'subject', 'body_html', 'reason')})
        body += _form('/apollo-outreach-prepare', fields, _button('Spróbuj ponownie z tą samą treścią', 'btn-approve'))
    return _page('Draft nie jest gotowy', '/apollo-outreach', body)


def render_recipient_form(sources, csrf):
    body = '<h1>Dodaj odbiorcę</h1><p class="ops-lead">Łączy firmę z researchu i osobę z Attio, a jeśli ich nie ma, tworzy nowe rekordy. Odbiorca zostaje wstrzymany. Bez kwalifikacji, draftu i wysyłki.</p>'
    items = [item for item in sources['items'] if not item.get('held')]
    if not items:
        body += _status('Brak zapisanego researchu firm. Odbiorca musi należeć do firmy z researchu.')
        return _page('Dodaj odbiorcę', '/apollo-recipient', body)
    options = ''.join(f'<option value="{escape(item["task_id"], quote=True)}">{escape(item["company"] + " — " + item["domain"])}</option>' for item in items)
    body += _card('Odbiorca', _form('/apollo-recipient-prepare', dict(csrf=csrf),
        f'<label>Firma z researchu<select name="source_task_id" required>{options}</select></label>'
        '<label>Adres e-mail<input type="email" name="email" required></label>'
        '<label>Imię<input name="first_name" required></label>'
        '<label>Nazwisko<input name="last_name" required></label>'
        '<label>Powód<input name="reason" required></label>'
        + _button('Dodaj odbiorcę', 'btn-approve')))
    if sources['has_more']:
        body += _status('Pokazano 100 najnowszych researchów.')
    return _page('Dodaj odbiorcę', '/apollo-recipient', body)


def render_recipient_result(result, csrf):
    subject = 'firmy' if result['stage'] == 'company' else 'osoby'
    key = result['company_sync_key'] if result['stage'] == 'company' else result['person_sync_key']
    body = '<h1>Odbiorca nie jest gotowy</h1>' + _status(f'Nie potwierdzono rekordu {subject} w Attio (stan: {escape(str(result["status"]))}). Nie powtarzamy zapisu automatycznie, żeby nie zrobić duplikatu.', True)
    body += _form('/apollo-recipient-reconcile', dict(csrf=csrf, request_key=key), _button('Sprawdź w Attio — tylko odczyt'))
    return _page('Odbiorca nie jest gotowy', '/apollo-recipient', body)


def render_recipient_reconcile(result):
    body = '<h1>Sprawdzono w Attio</h1>' + _status(f'Stan rekordu: {escape(str(result["status"]))}. Niczego nie zapisano. Jeśli stan to linked, wyślij <a href="/apollo-recipient">formularz odbiorcy</a> ponownie z tymi samymi danymi.')
    return _page('Sprawdzono w Attio', '/apollo-recipient', body)


_CASE_KINDS = {'send': 'Wysyłka', 'sequence_finish': 'Zakończenie sekwencji', 'attio_sync': 'Synchronizacja CRM', 'sent_identity': 'Identyfikatory maila',
               'draft': 'Draft', 'crm_note': 'Notatka CRM', 'unmatched_reply': 'Odpowiedź'}


def render_open_cases(cases):
    items = []
    for item in cases['items']:
        line = escape(_CASE_KINDS.get(item['kind'], item['kind']) + ': ' + item['summary'] + ' (' + item['timestamp'] + ')')
        items.append(f'<a href="{escape(item["action_path"], quote=True)}">{line}</a>' if item['action_path'] else line)
    body = '<h1>Sprawy do uwagi</h1><p class="ops-lead">Tylko odczyt. Otwarcie listy niczego nie ponawia i nie zmienia.</p>'
    body += _list(items, 'Brak spraw do uwagi.')
    if cases['has_more']:
        body += _status('Pokazano pierwsze ' + escape(str(cases['limit'])) + ' spraw.')
    if cases['scan_truncated']:
        body += _status('Sprawdzono tylko 100 najnowszych odebranych wiadomości.')
    if not cases['replies_checked']:
        body += _status('Odpowiedzi nie zostały sprawdzone: brak połączenia z kontrolami odbiorcy.')
    return _page('Sprawy do uwagi', '/apollo-cases', body)


def render_reply_refresh(result):
    body = '<a class="ops-back" href="/apollo-replies">Odpowiedzi Gmail</a><h1>Odczyt odpowiedzi</h1><p class="ops-lead">Odczytano wyłącznie wątki zapisanych wysłanych maili. Nic nie wysłano, nie zatrzymano ani nie oceniono intencji.</p>'
    body += _text_list('Wynik', [label + ': ' + str(result[key]) for label, key in (('Sprawdzone wątki', 'threads_checked'), ('Pobrane wiadomości', 'fetched'), ('Nowe zapisane', 'inserted'),
                       ('Już zapisane wcześniej', 'duplicates'), ('Wstrzymane do wyjaśnienia', 'held'), ('Nowo powiązane wysłane maile', 'identities_acquired'))])
    if result['identities_held']:
        body += _status('Apollo nie podało jeszcze identyfikatorów ' + escape(str(len(result['identities_held']))) + ' wysłanych maili ('
                        + escape(', '.join(sorted(set(result['identities_held'])))) + '). To zwykle kilka minut po wysyłce; odpowiedzi w tych wątkach pojawią się po ponownym odczycie.')
    if result['thread_errors']:
        body += _status('Nie odczytano części danych: ' + escape(', '.join(sorted(set(result['thread_errors'])))), True)
    if result['more_threads'] or result['more_messages']:
        body += _status('Odczyt ograniczony limitem. Użyj odczytu ponownie.')
    return _page('Odczyt odpowiedzi', '/apollo-replies', body)


def render_reply_sequences(context, csrf):
    href = escape('/apollo-reply?' + urlencode({'event_key': context['event_key']}), quote=True)
    body = f'<a class="ops-back" href="{href}">Odpowiedź</a><h1>Sekwencje wskazanego kontaktu</h1><p class="ops-lead">{escape(context["contact_email"])}</p>'
    body += '<p class="ops-lead">Odczyt członkostwa nie uruchamia stopu i nie potwierdza finished.</p>'
    if not context['sequence_ids']:
        body += _status('Apollo nie zwróciło aktualnego członkostwa w sekwencji. Nie tworzymy ani nie zgadujemy celu zakończenia.')
    for sequence_id in context['sequence_ids']:
        fields = dict(csrf=csrf, event_key=context['event_key'], expected_fingerprint=context['reply_fingerprint'], sequence_id=sequence_id)
        body += _card('Sekwencja', f'<code class="ops-mono">{escape(sequence_id)}</code>' + _form('/apollo-reply-finish-prepare', fields,
                      '<label>Powód zakończenia<textarea name="reason" maxlength="2000" required></textarea></label>'
                      + _button('Przygotuj dokładny cel do zatwierdzenia — bez operacji w Apollo')))
    return _page('Sekwencje kontaktu', '/apollo-finishes', body)


def render_apollo_finish(context, csrf):
    target = context['target']
    body = '<a class="ops-back" href="/apollo-finishes">Cele zakończenia sekwencji</a><h1>Dokładny cel operacji Apollo</h1>'
    body += _card('Cel', _facts([('Konto', target['account_email']), ('Kontakt', target['contact_email']), ('ID kontaktu', target['contact_id']),
                                 ('ID sekwencji', target['sequence_id']), ('Powód', target['reason']), ('Stan żądania', context['status']), ('Odcisk celu', context['target_sha256'])]))
    body += '<p class="ops-lead">Przyjęcie żądania nie potwierdza zakończenia sekwencji. Odczyt finished dotyczy tego kontaktu i tej sekwencji; nie gwarantuje cofnięcia wiadomości już w locie.</p>'
    if context['read_incomplete']:
        body += _status('Poprzedni odczyt nie ma zapisanego wyniku.')
    if context['observation'] is not None:
        body += _card('Ostatni zapisany odczyt', f'<pre class="ops-mono">{escape(json.dumps(context["observation"], ensure_ascii=False))}</pre>')
    fields = dict(csrf=csrf, request_key=context['request_key'], expected_target_sha256=context['target_sha256'])
    if context['can_request']:
        if context.get('not_dispatched_code'):
            body += _status('Poprzednia próba nie została wysłana do Apollo (' + escape(context['not_dispatched_code']) + '). Nic nie zmieniono, możesz spróbować ponownie.')
        body += _form('/apollo-finish-execute', fields, _button('Zleć zakończenie tej sekwencji dla wskazanego kontaktu', 'btn-approve', 'finish_once'))
    elif context['status'] != 'prepared':
        if context.get('uncertain_code'):
            body += _status('Powód niepewnego wyniku: ' + escape(context['uncertain_code']) + '. Sprawdź stan odczytem.', True)
        body += _status('Żądanie było już podejmowane. Nie ponawiamy go automatycznie.')
        body += _form('/apollo-finish-execute', fields, _button('Odczytaj stan — bez ponawiania operacji', 'btn-revisions', 'observe'))
    else:
        body += _status('Zadanie zakończone lub anulowane. Nowa operacja jest zablokowana.')
    return _page('Dokładny cel operacji Apollo', '/apollo-finishes', body)


def render_apollo_reply(preview, csrf):
    proposal = preview['proposal']
    route = proposal['route']
    body = '<a class="ops-back" href="/apollo-replies">Odpowiedzi Gmail</a><h1>Przegląd odpowiedzi</h1><p class="ops-lead">Dopasowanie techniczne nie uwierzytelnia nadawcy ani nie klasyfikuje intencji.</p>'
    message = preview.get('message')
    if message:
        for label, key in (('Nagłówek nadawcy', 'sender'), ('Temat', 'subject'), ('Pełna treść odpowiedzi — bez wykonywania HTML', 'body')):
            body += _card(label, f'<pre class="ops-pre">{escape(message[key])}</pre>')
    reasons = {'verified_recipient_context_missing': 'Wiadomość została rozpoznana, ale nie ma zweryfikowanego powiązania z kontaktem CRM.',
               'unresolved_provider_content_conflict': 'Gmail zwrócił sprzeczne treści. Wymagane wyjaśnienie.',
               'identity_index_limit': 'Zbyt wiele możliwych dopasowań. Wymagane wyjaśnienie.'}
    body += _status(escape(reasons.get(route.get('reason'), 'Dopasowanie: ' + str(route['status']))))
    if preview.get('decision_recorded'):
        body += _status('Zapisano wcześniejsze przejęcie rozmowy. To potwierdzenie historycznej decyzji; aktualny stan kontaktu może być później zmieniony osobno.')
    if preview.get('crm_history'):
        labels = {'created': 'Historia tej decyzji została dopisana do kontaktu w Attio.',
                  'not_recorded': 'Historia tej decyzji nie została jeszcze dopisana do Attio.',
                  'attempting': 'Zapis historii został rozpoczęty. Wynik wymaga potwierdzenia; nie ponawiamy zapisu.',
                  'uncertain': 'Nie potwierdzono zapisu historii w Attio; nie ponawiamy zapisu.',
                  'not_dispatched': 'Zapis do Attio nie został wysłany. Możesz ponowić go na stronie Historia CRM.',
                  'unconfirmed': 'Nie można potwierdzić historii Attio. Nie oznacza to cofnięcia decyzji operatora.'}
        body += _status(escape(labels.get(preview['crm_history'].get('status'), labels['unconfirmed'])))
    fields = dict(csrf=csrf, event_key=proposal['event_key'], expected_fingerprint=preview['fingerprint'])
    if preview['available']:
        body += _card('Przejęcie rozmowy', _form('/apollo-reply-takeover', fields,
                      '<label>Powód przejęcia rozmowy<textarea name="reason" maxlength="4000" required></textarea></label>'
                      + _button('Przejmuję rozmowę — zablokuj nowe wysyłki z Buhhu', 'btn-approve')))
    else:
        body += '<p class="ops-lead">Nowa akcja przejęcia nie jest dostępna w tym stanie.</p>'
    if preview.get('decision_recorded') and preview.get('local_state') == 'human_owned' and route['status'] == 'candidate':
        body += _form('/apollo-reply-sequences', fields, _button('Sprawdź sekwencje tego kontaktu w Apollo — tylko odczyt'))
    body += '<p class="ops-lead">Ta akcja nie potwierdza zatrzymania sekwencji Apollo ani cofnięcia już zakolejkowanych wiadomości.</p>'
    body += f'<details class="ops-trace"><summary>Ślad decyzji</summary><pre class="ops-mono">{escape(json.dumps(proposal, ensure_ascii=False))}</pre></details>'
    return _page('Przegląd odpowiedzi', '/apollo-replies', body)
