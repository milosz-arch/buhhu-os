"""Three-column review screen for real Apollo drafts and recipient qualification.

Pure server-side rendering with the approved Indavio CSS and brand symbol. Form
actions and fields are the frozen POST contract. No network, DB, filesystem,
clock or logging. Provider and evidence text is untrusted and always escaped.
"""

from html import escape
import json
from urllib.parse import urlencode

from .workspace_brand import SYMBOL
from .workspace_style import CSS

TEXT = {
    'pl': {
        'title': 'Przegląd draftu Apollo',
        'brand_sub': '/ przegląd Apollo',
        'queue_title': 'Kolejka Apollo',
        'sender': 'Nadawca',
        'recipient': 'Odbiorca',
        'subject': 'Temat',
        'decision': 'Decyzja',
        'waiting': 'Oczekuje',
        'tracking': 'Ustawienia śledzenia',
        'attempt': 'Próba wysyłki',
        'no_attempt': 'Nie zapisano próby wysyłki.',
        'grant': 'Zgoda',
        'grant_until': 'termin',
        'grant_heading': 'Zgoda na pojedynczą próbę wysyłki',
        'grant_notice': 'Dotyczy dokładnie tej wersji. Zapis zgody nie wysyła maila. Odwołanie nie cofa wiadomości już przekazanej do Apollo. Sprawdzenie draftu przed wysłaniem nie gwarantuje braku zewnętrznej zmiany w ostatniej chwili.',
        'grant_expiry': 'Wygaśnięcie zgody — ISO 8601 ze strefą (np. +01:00)',
        'grant_placeholder': 'RRRR-MM-DDTHH:MM:SS+01:00',
        'attempt_exists': 'Próba wysyłki już istnieje. Zgody nie można udzielić ponownie, a jej odwołanie nie cofnęłoby wiadomości.',
        'grant_used': 'Ta zgoda jest zużyta i nie można jej odnowić. Nowa wysyłka wymaga nowego przeglądu draftu.',
        'reason': 'Uzasadnienie',
        'approve_ver': 'Zatwierdź wersję',
        'changes_ver': 'Poproś o poprawki',
        'reject_ver': 'Odrzuć wersję',
        'grant_btn': 'Zezwól na jedną próbę do wskazanego terminu',
        'revoke_btn': 'Odwołaj zgodę',
        'send_once_btn': 'Wykonaj jedną próbę wysyłki',
        'observe_btn': 'Sprawdź wynik w Apollo — bez ponawiania wysyłki',
        'observe_identity_btn': 'Sprawdź powiązanie z Gmailem — tylko odczyt',
        'qualification': 'Kwalifikacja odbiorcy',
        'recipient_status': 'Status odbiorcy',
        'recheck': 'Stan z chwili odczytu; zostanie sprawdzony ponownie przed wysyłką.',
        'activate_notice': 'Odbiorca jest zakwalifikowany i wstrzymany. Aktywacja dopuszcza kontakt z tą osobą. Nie zatwierdza treści, nie daje zgody na wysyłkę i niczego nie wysyła.',
        'activate_reason': 'Powód aktywacji',
        'activate_btn': 'Aktywuj odbiorcę',
        'agent_assessment': 'Ocena agenta do przeglądu',
        'assessment_notice': 'Zapis oceny nie aktywuje kontaktu i nie wysyła wiadomości.',
        'save_assessment': 'Zapisz ocenę bez wysyłki',
        'reject_assessment': 'Odrzuć ocenę',
        'assessment_reason': 'Uzasadnienie decyzji',
        'criterion': 'Kryterium',
        'assessment_status': 'Ocena',
        'sources': 'Źródła',
        'valid_until': 'Ważność oceny',
        'captured': 'zapis',
        'check_true': 'Potwierdzone w ocenie',
        'check_false': 'Niespełnione według oceny',
        'check_none': 'Brak oceny',
        'back_queue': 'Wszystkie drafty Apollo',
        'nav_replies': 'Odpowiedzi Gmail',
        'nav_research': 'Research Sweep Lab',
        'notice': 'Zapis decyzji nie wysyła wiadomości.',
        'execution_disabled': 'Wykonanie wysyłki jest wyłączone w tej instancji panelu.',
        'send_blocked': 'Nowa wysyłka zablokowana: integracja kwalifikacji odbiorcy nie potwierdziła gotowości. Odczyt wyniku istniejącej próby pozostaje dostępny.',
        'has_more_assessments': 'Więcej ocen znajduje się w kolejce Core.',
        'no_assessments': 'Brak zapisanej oceny agenta dla tej wersji wiadomości.',
        'assessment_held': 'Ocena wymaga poprawy źródeł lub powiązania z odbiorcą. Nie zostanie użyta do kwalifikacji.',
        'assessment_invalid': 'Ocena jest niepełna lub wygasła. Przyjęcie kwalifikacji jest zablokowane.',
        'provider_status_note': 'Status dostawcy nie potwierdza dostarczenia do inboxa. Automatyczne ponowienie jest wyłączone.',
        'reply_binding': 'Powiązanie odpowiedzi',
        'state_unknown': 'Stan nieznany',
        'grant_states': {'active': 'Aktywna', 'revoked': 'Odwołana', 'expired': 'Wygasła'},
        'decisions': {'approve': 'Zatwierdzona', 'changes_requested': 'Poproszono o poprawki', 'reject': 'Odrzucona'},
        'attempt_states': {
            'attempting': 'Próba rozpoczęta — wynik nieustalony',
            'held': 'Wstrzymano przed wysyłką',
            'uncertain': 'Wynik nieznany — nie ponawiaj',
            'accepted': 'Apollo przyjęło żądanie',
            'completed': 'Apollo raportuje completed',
            'failed': 'Apollo raportuje failed',
        },
        'identity_states': {
            'identity_observed': 'Wiadomość powiązana z identyfikatorami Gmaila. Nie jest to ocena intencji odpowiedzi.',
            'not_observed': 'Powiązanie identyfikatorów Apollo i Gmaila nie zostało jeszcze potwierdzone. Tuż po wysyłce to normalne: Apollo podaje je po kilku minutach.',
            'not_configured': 'Powiązanie odpowiedzi nie jest skonfigurowane.',
        },
        'recipient_reasons': {
            'integration_unavailable': 'Kontrola kwalifikacji nie jest podłączona.',
            'binding_missing': 'Wiadomość nie ma przypisanego zweryfikowanego odbiorcy z CRM.',
            'suppressed': 'Kontakt lub firma ma aktywną blokadę kontaktu.',
            'conversation_stopped': 'Dalszy kontakt jest wstrzymany, zatrzymany lub przejęty przez człowieka.',
            'eligibility_missing_or_expired': 'Kwalifikacja odbiorcy jest niepełna, negatywna lub wygasła.',
            'identity_unverified': 'Nie można potwierdzić zgodności odbiorcy z kontekstem CRM.',
            'qualification_source_stale': 'Źródłowa ocena została zmieniona lub wycofana. Kwalifikacja wymaga ponownego przeglądu.',
            'eligible': 'Kwalifikacja odbiorcy jest aktualna. Nadal wymagana jest zgoda na dokładną wiadomość.',
        },
        'recipient_unknown': 'Nie można potwierdzić kwalifikacji odbiorcy.',
        'criterion_labels': {
            'identity': 'Tożsamość odbiorcy', 'jurisdiction': 'Kraj i kontekst', 'lawful_route': 'Podstawa kontaktu',
            'source': 'Źródło danych', 'business_relevance': 'Związek biznesowy', 'history': 'Historia kontaktu',
            'sender': 'Nadawca', 'language': 'Język', 'freshness': 'Aktualność',
        },
    },
    'en': {
        'title': 'Apollo draft review',
        'brand_sub': '/ Apollo review',
        'queue_title': 'Apollo queue',
        'sender': 'Sender',
        'recipient': 'Recipient',
        'subject': 'Subject',
        'decision': 'Decision',
        'waiting': 'Pending',
        'tracking': 'Tracking settings',
        'attempt': 'Send attempt',
        'no_attempt': 'No send attempt recorded.',
        'grant': 'Release',
        'grant_until': 'until',
        'grant_heading': 'Release for one send attempt',
        'grant_notice': 'Applies to exactly this version. Recording a release does not send email. Revoking does not recall a message already handed to Apollo. Rechecking the draft cannot rule out an outside edit at the last moment.',
        'grant_expiry': 'Release expiry — ISO 8601 with time zone (e.g. +01:00)',
        'grant_placeholder': 'YYYY-MM-DDTHH:MM:SS+01:00',
        'attempt_exists': 'A send attempt already exists. The release cannot be granted again, and revoking it would not recall the message.',
        'grant_used': 'This release is used up and cannot be renewed. A new send needs a new draft review.',
        'reason': 'Reason',
        'approve_ver': 'Approve version',
        'changes_ver': 'Request changes',
        'reject_ver': 'Reject version',
        'grant_btn': 'Allow one attempt until this time',
        'revoke_btn': 'Revoke release',
        'send_once_btn': 'Run one send attempt',
        'observe_btn': 'Check result in Apollo — no resend',
        'observe_identity_btn': 'Check Gmail link — read only',
        'qualification': 'Recipient qualification',
        'recipient_status': 'Recipient status',
        'recheck': 'State at read time; checked again before sending.',
        'activate_notice': 'The recipient is qualified and paused. Activation allows contact with this person. It does not approve the content, release a send or send anything.',
        'activate_reason': 'Reason for activation',
        'activate_btn': 'Activate recipient',
        'agent_assessment': 'Agent assessment for review',
        'assessment_notice': 'Saving an assessment does not activate the contact or send email.',
        'save_assessment': 'Save assessment without sending',
        'reject_assessment': 'Reject assessment',
        'assessment_reason': 'Reason for decision',
        'criterion': 'Criterion',
        'assessment_status': 'Assessment',
        'sources': 'Sources',
        'valid_until': 'Assessment valid until',
        'captured': 'captured',
        'check_true': 'Confirmed in assessment',
        'check_false': 'Not met according to assessment',
        'check_none': 'Not assessed',
        'back_queue': 'All Apollo drafts',
        'nav_replies': 'Gmail replies',
        'nav_research': 'Sweep Lab research',
        'notice': 'Recording a decision does not send email.',
        'execution_disabled': 'Sending is disabled in this panel instance.',
        'send_blocked': 'New send blocked: recipient qualification did not confirm readiness. Reading the result of an existing attempt stays available.',
        'has_more_assessments': 'More assessments are in the Core queue.',
        'no_assessments': 'No agent assessment recorded for this message version.',
        'assessment_held': 'The assessment needs better sources or a recipient link. It will not be used for qualification.',
        'assessment_invalid': 'The assessment is incomplete or expired. Accepting qualification is blocked.',
        'provider_status_note': 'Provider status does not confirm inbox delivery. Automatic retry is disabled.',
        'reply_binding': 'Reply link',
        'state_unknown': 'Unknown state',
        'grant_states': {'active': 'Active', 'revoked': 'Revoked', 'expired': 'Expired'},
        'decisions': {'approve': 'Approved', 'changes_requested': 'Changes requested', 'reject': 'Rejected'},
        'attempt_states': {
            'attempting': 'Attempt started — result not established',
            'held': 'Held before sending',
            'uncertain': 'Result unknown — do not retry',
            'accepted': 'Apollo accepted the request',
            'completed': 'Apollo reports completed',
            'failed': 'Apollo reports failed',
        },
        'identity_states': {
            'identity_observed': 'Apollo and Gmail identifiers confirmed. This does not assess reply intent.',
            'not_observed': 'Apollo and Gmail identifiers not confirmed yet. Right after sending this is normal: Apollo provides them after a few minutes.',
            'not_configured': 'Reply linking is not configured.',
        },
        'recipient_reasons': {
            'integration_unavailable': 'The qualification check is not connected.',
            'binding_missing': 'The message has no verified CRM recipient.',
            'suppressed': 'The contact or company has an active contact block.',
            'conversation_stopped': 'Further contact is paused, stopped or taken over by a person.',
            'eligibility_missing_or_expired': 'Recipient qualification is incomplete, negative or expired.',
            'identity_unverified': 'The recipient cannot be confirmed against the CRM context.',
            'qualification_source_stale': 'The source assessment changed or was withdrawn. Qualification needs a new review.',
            'eligible': 'Recipient qualification is current. Approval of the exact message is still required.',
        },
        'recipient_unknown': 'Recipient qualification cannot be confirmed.',
        'criterion_labels': {
            'identity': 'Recipient identity', 'jurisdiction': 'Country and context', 'lawful_route': 'Basis for contact',
            'source': 'Data source', 'business_relevance': 'Business relevance', 'history': 'Contact history',
            'sender': 'Sender', 'language': 'Language', 'freshness': 'Freshness',
        },
    },
}

EXTRA_CSS = """
body { height: auto; min-height: 100vh; overflow: auto; background-color: var(--paper); color: var(--ink); }
header.app-header { background: #FFFFFF; border-bottom: 1px solid var(--border); padding: 12px 28px; display: flex; justify-content: space-between; align-items: center; }
.brand-wrap { display: flex; align-items: center; gap: 12px; }
.brand-logo { display: flex; align-items: center; gap: 8px; font-weight: 800; font-size: 1.15rem; color: var(--ink); letter-spacing: -0.02em; }
.brand-logo svg { width: 22px; height: 22px; flex: none; }
.brand-sub { color: var(--text-muted); font-size: 0.85rem; font-weight: 500; }

.workspace-3col { display: grid; grid-template-columns: 340px minmax(500px, 1fr) 380px; flex: 1; min-height: 0; }
.col-queue { background: #FFFFFF; border-right: 1px solid var(--border); display: flex; flex-direction: column; padding: 16px; }
.queue-title { font-size: 0.85rem; font-weight: 800; text-transform: uppercase; color: var(--text-muted); margin-bottom: 12px; }
.queue-item { display: block; padding: 10px 12px; border-radius: 6px; text-decoration: none; color: var(--ink); font-size: 0.85rem; border: 1px solid transparent; margin-bottom: 6px; overflow-wrap: anywhere; }
.queue-item:hover { background: #F8FAFC; }
.queue-item.active { background: #EFF6FF; border-color: var(--blue); }
.queue-nav { margin-top: 12px; font-size: 0.78rem; display: flex; flex-direction: column; gap: 8px; }

.col-center { display: flex; flex-direction: column; padding: 24px; gap: 20px; min-width: 0; }
.col-context { background: #FAFBFD; border-left: 1px solid var(--border); padding: 24px; display: flex; flex-direction: column; gap: 18px; min-width: 0; }

.email-sheet { background: #FFFFFF; border: 1px solid var(--border); border-radius: 8px; overflow: hidden; display: flex; flex-direction: column; }
.email-meta { background: #FAFBFD; border-bottom: 1px solid var(--border); padding: 16px 22px; font-size: 0.82rem; display: flex; flex-direction: column; gap: 8px; }
.meta-row { display: grid; grid-template-columns: 80px 1fr; align-items: baseline; }
.meta-lbl { color: var(--text-subtle); font-weight: 600; }
.meta-val { color: var(--ink); font-family: ui-monospace, SFMono-Regular, Menlo, monospace; overflow-wrap: anywhere; }
.meta-subject { font-weight: 700; font-family: inherit; font-size: 0.95rem; }
.email-body { padding: 22px; font-size: 0.92rem; line-height: 1.6; color: #1E293B; white-space: pre-wrap; overflow-wrap: anywhere; margin: 0; }

.decision-box { background: #FFFFFF; border: 1px solid var(--border); border-radius: 8px; padding: 20px; box-shadow: 0 1px 3px rgba(0,0,0,0.03); }
.db-label { font-size: 0.75rem; font-weight: 700; text-transform: uppercase; letter-spacing: 0.05em; color: var(--text-muted); margin-bottom: 6px; }
.db-desc { font-size: 0.82rem; color: var(--ink); margin-bottom: 14px; }
.db-section { margin-top: 14px; border-top: 1px solid var(--border); padding-top: 12px; font-size: 0.82rem; }
.db-section p { margin-bottom: 8px; }
.db-status { color: var(--text-muted); }
.db-blocked { color: var(--status-red); }
.db-actions { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.btn-act { padding: 9px 18px; border-radius: 6px; font-weight: 700; font-size: 0.82rem; cursor: pointer; border: 1px solid transparent; min-height: 44px; display: inline-flex; align-items: center; justify-content: center; }
.btn-act:focus-visible, a:focus-visible, textarea:focus-visible, input:focus-visible { outline: 2px solid var(--blue); outline-offset: 2px; }
.btn-approve { background: var(--blue); color: #FFFFFF; }
.btn-approve:hover { background: #1a3ae6; }
.btn-revisions { background: #FFFFFF; border-color: var(--border); color: var(--ink); }
.btn-reject { background: #FFFFFF; border-color: var(--border); color: var(--status-red); }

.c-card { background: #FFFFFF; border: 1px solid var(--border); border-radius: 6px; padding: 14px 16px; }
.c-label { font-size: 0.72rem; font-weight: 800; text-transform: uppercase; letter-spacing: 0.05em; color: var(--text-muted); margin-bottom: 6px; }
.c-text { font-size: 0.82rem; line-height: 1.5; color: var(--ink); overflow-wrap: anywhere; }
.c-note { font-size: 0.75rem; color: var(--text-muted); margin-top: 4px; overflow-wrap: anywhere; }
.c-ok { color: var(--status-green); font-weight: 600; }
.c-bad { color: var(--status-red); font-weight: 600; }
.c-binding { margin-top: 8px; font-size: 0.75rem; background: #F8FAFC; padding: 8px; border-radius: 4px; border: 1px solid var(--border); }
.c-pre { font-size: 0.75rem; font-family: ui-monospace, monospace; white-space: pre-wrap; overflow-wrap: anywhere; }
.audit-grid { display: grid; grid-template-columns: 100px 1fr; gap: 4px 10px; font-size: 0.72rem; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; margin-top: 6px; }
.ag-lbl { color: var(--text-subtle); }
.ag-val { color: var(--ink); overflow-wrap: anywhere; margin: 0; }

.decision-box textarea, .decision-box input:not([type="hidden"]), .c-card textarea { display: block; width: 100%; padding: 10px; border: 1px solid var(--border); border-radius: 6px; font: inherit; font-size: 0.85rem; margin-top: 6px; margin-bottom: 12px; }
.c-card table { width: 100%; border-collapse: collapse; font-size: 0.78rem; margin-bottom: 10px; }
.c-card th, .c-card td { text-align: left; padding: 6px 8px; border-bottom: 1px solid var(--border); overflow-wrap: anywhere; }
.c-card th { color: var(--text-muted); font-weight: 600; }

@media (max-width: 1099px) {
  .workspace-3col { display: block; }
  .col-queue, .col-center, .col-context { border-right: none; border-left: none; border-bottom: 1px solid var(--border); }
}
"""


def _hidden(fields):
    return ''.join(f'<input type="hidden" name="{k}" value="{escape(v, quote=True)}">' for k, v in fields.items())


def _review_href(review_id):
    return '/apollo-review?' + escape(urlencode({'id': review_id}), quote=True)


def render_apollo_review(review, csrf, *, attempt=None, grant=None, execution_enabled=False, send_enabled=None, recipient_status=None, qualification_context=None, lang='pl', queue_items=None):
    """Same actions and rules as the backend contract; eligibility never grants a send."""
    if send_enabled is None:
        send_enabled = execution_enabled
    if recipient_status is not None and recipient_status.get('eligible') is not True:
        send_enabled = False
    t = TEXT.get(lang, TEXT['pl'])
    snapshot = review['snapshot']
    expected = snapshot['expectation']
    hidden = _hidden({'csrf': csrf, 'review_id': review['review_id'], 'expected_digest': review['digest']})
    queue_html = _queue(review, expected, queue_items, t)
    center_html = _center(review, expected, hidden, attempt, grant, execution_enabled, send_enabled, t)
    context_html = _context(review, snapshot, expected, csrf, attempt, recipient_status, qualification_context, t)
    return f"""<!DOCTYPE html>
<html lang="{'en' if t is TEXT['en'] else 'pl'}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{t['title']} — Indavio</title>
<style>{CSS}
{EXTRA_CSS}</style>
</head>
<body>
<header class="app-header">
  <div class="brand-wrap">
    <div class="brand-logo">{SYMBOL}<span>INDAVIO</span></div>
    <span class="brand-sub">{t['brand_sub']}</span>
  </div>
</header>
<main class="workspace-3col">
  <aside class="col-queue" aria-label="{t['queue_title']}">{queue_html}</aside>
  <section class="col-center" aria-label="{t['title']}">{center_html}</section>
  <aside class="col-context" aria-label="{t['qualification']}">{context_html}</aside>
</main>
</body>
</html>"""


def _queue(review, expected, queue_items, t):
    items = queue_items or [review]
    html = f'<div class="queue-title">{t["queue_title"]}</div>'
    for item in items:
        exp = item['snapshot']['expectation']
        active = ' active' if item['review_id'] == review['review_id'] else ''
        html += (f'<a class="queue-item{active}" href="{_review_href(item["review_id"])}">{escape(exp["recipient"])}'
                 f'<br><small style="color:var(--text-muted);">{escape(exp["subject"])}</small></a>')
    return html + (f'<nav class="queue-nav"><a href="/apollo-reviews">{t["back_queue"]}</a>'
                   f'<a href="/apollo-replies">{t["nav_replies"]}</a>'
                   f'<a href="/sweep-research">{t["nav_research"]}</a></nav>')


def _center(review, expected, hidden, attempt, grant, execution_enabled, send_enabled, t):
    html = '<div class="email-sheet"><div class="email-meta">'
    for label, value, extra in ((t['sender'], expected['sender'], ''), (t['recipient'], expected['recipient'], ''),
                                (t['subject'], expected['subject'], ' meta-subject')):
        html += f'<div class="meta-row"><span class="meta-lbl">{label}:</span><span class="meta-val{extra}">{escape(value)}</span></div>'
    html += f'</div><pre class="email-body">{escape(expected["body_html"])}</pre></div>'
    html += f'<div class="decision-box"><div class="db-label">{t["decision"]}</div><p class="db-desc">{t["notice"]}</p>'
    if review['decision'] is None:
        html += (f'<form method="post" action="/apollo-decision">{hidden}'
                 f'<label>{t["reason"]}<textarea name="reason" maxlength="4000" rows="2"></textarea></label><div class="db-actions">'
                 f'<button class="btn-act btn-approve" name="decision" value="approve">{t["approve_ver"]}</button>'
                 f'<button class="btn-act btn-revisions" name="decision" value="changes_requested">{t["changes_ver"]}</button>'
                 f'<button class="btn-act btn-reject" name="decision" value="reject">{t["reject_ver"]}</button></div></form>')
    else:
        label = t['decisions'].get(review['decision'], review['decision'])
        html += f'<p role="status" class="c-text"><strong>{escape(label)}</strong></p>'
    if grant is not None:
        key = 'active' if grant['active'] else ('revoked' if grant['revoked'] else 'expired')
        html += f'<p role="status" class="c-text">{t["grant"]}: {t["grant_states"][key]}; {t["grant_until"]}: {escape(str(grant["expires_at"]))}</p>'
    if review['decision'] == 'approve':
        html += _release(hidden, attempt, grant, t)
        if execution_enabled:
            html += _execution(hidden, attempt, grant, send_enabled, t)
        else:
            html += f'<div class="db-section"><p role="status" class="db-status">{t["execution_disabled"]}</p></div>'
    return html + '</div>'


def _release(hidden, attempt, grant, t):
    html = f'<div class="db-section"><div class="db-label">{t["grant_heading"]}</div><p>{t["grant_notice"]}</p>'
    if attempt is not None:
        html += f'<p role="status" class="db-status">{t["attempt_exists"]}</p>'
    elif grant is None:
        html += (f'<form method="post" action="/apollo-release">{hidden}<label>{t["grant_expiry"]}'
                 f'<input name="expires_at" maxlength="100" placeholder="{t["grant_placeholder"]}"></label>'
                 f'<div class="db-actions"><button class="btn-act btn-revisions" name="operation" value="grant">{t["grant_btn"]}</button></div></form>')
    elif grant['active']:
        html += (f'<form method="post" action="/apollo-release">{hidden}<input type="hidden" name="expires_at" value="">'
                 f'<div class="db-actions"><button class="btn-act btn-reject" name="operation" value="revoke">{t["revoke_btn"]}</button></div></form>')
    else:
        html += f'<p role="status" class="db-status">{t["grant_used"]}</p>'
    return html + '</div>'


def _execution(hidden, attempt, grant, send_enabled, t):
    buttons = ''
    if send_enabled and attempt is None and grant is not None and grant['active']:
        buttons += f'<button class="btn-act btn-approve" name="operation" value="send_once">{t["send_once_btn"]}</button>'
    if attempt is not None and attempt['status'] in ('attempting', 'uncertain', 'accepted'):
        buttons += f'<button class="btn-act btn-revisions" name="operation" value="observe">{t["observe_btn"]}</button>'
    if attempt is not None and attempt['status'] == 'completed' and attempt.get('identity_context', {}).get('status') == 'not_observed':
        buttons += f'<button class="btn-act btn-revisions" name="operation" value="observe">{t["observe_identity_btn"]}</button>'
    html = '<div class="db-section">'
    if buttons:
        html += f'<form method="post" action="/apollo-execute">{hidden}<div class="db-actions">{buttons}</div></form>'
    if not send_enabled:
        html += f'<p role="status" class="db-blocked">{t["send_blocked"]}</p>'
    return html + '</div>'


def _context(review, snapshot, expected, csrf, attempt, recipient_status, qualification_context, t):
    html = ''
    if recipient_status is not None:
        message = t['recipient_reasons'].get(recipient_status.get('reason'), t['recipient_unknown'])
        tone = 'c-ok' if recipient_status.get('eligible') is True else 'c-bad'
        html += (f'<div class="c-card"><div class="c-label">{t["qualification"]}</div><p role="status" class="c-text {tone}">{escape(message)}</p>'
                 f'<p class="c-note">{t["recheck"]}</p>')
        if recipient_status.get('can_activate') is True:
            fields = {'csrf': csrf, 'review_id': review['review_id'], 'expected_digest': review['digest']}
            html += (f'<form method="post" action="/apollo-recipient-activate">{_hidden(fields)}<p class="c-note">{t["activate_notice"]}</p>'
                     f'<label class="c-text">{t["activate_reason"]}<textarea name="reason" maxlength="4000" rows="2" required></textarea></label>'
                     f'<button class="btn-act btn-revisions">{t["activate_btn"]}</button></form>')
        html += '</div>'
    if qualification_context is not None:
        html += _qualification(qualification_context, review, csrf, t)
    html += f'<div class="c-card"><div class="c-label">{t["attempt"]}</div>'
    if attempt is None:
        html += f'<p role="status" class="c-text">{t["no_attempt"]}</p>'
    else:
        label = t['attempt_states'].get(attempt['status'], t['state_unknown'])
        html += f'<p role="status" class="c-text"><strong>{escape(label)}</strong></p><p class="c-note">{t["provider_status_note"]}</p>'
        identity = attempt.get('identity_context')
        if identity:
            text = t['identity_states'].get(identity.get('status'), t['state_unknown'])
            html += f'<div class="c-binding"><strong>{t["reply_binding"]}:</strong> {escape(text)}</div>'
    html += '</div>'
    tracking = json.dumps({k: expected[k] for k in ('tracking_enabled', 'click_tracking_enabled', 'open_tracking_enabled')})
    html += f'<div class="c-card"><div class="c-label">{t["tracking"]}</div><pre class="c-pre">{escape(tracking)}</pre></div>'
    html += '<div class="c-card"><div class="c-label">Audit · SHA-256</div><dl class="audit-grid">'
    for label, value in (('Review ID', review['review_id']), ('Digest', review['digest']), ('Apollo ID', snapshot['apollo_message_id'])):
        html += f'<dt class="ag-lbl">{label}</dt><dd class="ag-val">{escape(value)}</dd>'
    return html + '</dl></div>'


def _qualification(context, review, csrf, t):
    html = f'<section class="c-card"><div class="c-label">{t["agent_assessment"]}</div><p class="c-note">{t["assessment_notice"]}</p>'
    if not context['items']:
        html += f'<p class="c-text">{t["no_assessments"]}</p>'
    for item in context['items']:
        if item['held']:
            html += f'<p class="c-text c-bad">{t["assessment_held"]}</p>'
            continue
        html += f'<article><table><thead><tr><th>{t["criterion"]}</th><th>{t["assessment_status"]}</th><th>{t["sources"]}</th></tr></thead><tbody>'
        for key, label in t['criterion_labels'].items():
            value = item['checks'][key]
            state = t['check_true'] if value is True else (t['check_false'] if value is False else t['check_none'])
            html += f'<tr><th>{label}</th><td>{state}</td><td>{escape("; ".join(item["sources"][key]))}</td></tr>'
        html += f'</tbody></table><p class="c-note">{t["valid_until"]}: {escape(item["valid_until"])}</p>'
        for evidence in item['evidence']:
            html += f'<p class="c-note">{escape(evidence["reference"])} — {escape(evidence["note"])} ({t["captured"]}: {escape(evidence["captured_at"])})</p>'
        fields = {'csrf': csrf, 'review_id': review['review_id'], 'task_id': item['task_id'], 'task_version': str(item['task_version']),
                  'expected_digest': review['digest'], 'assessment_fingerprint': item['fingerprint']}
        html += (f'<form method="post" action="/apollo-qualification">{_hidden(fields)}'
                 f'<label class="c-text">{t["assessment_reason"]}<textarea name="reason" maxlength="4000" rows="2" required></textarea></label>')
        if item['acceptable']:
            html += f'<button class="btn-act btn-approve" name="decision" value="accept">{t["save_assessment"]}</button>'
        else:
            html += f'<p class="c-text c-bad">{t["assessment_invalid"]}</p>'
        html += f'<button class="btn-act btn-reject" name="decision" value="reject">{t["reject_assessment"]}</button></form></article>'
    if context['has_more']:
        html += f'<p class="c-note">{t["has_more_assessments"]}</p>'
    return html + '</section>'
