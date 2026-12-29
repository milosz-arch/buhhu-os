"""Server-rendered decision workspace. Navigation never authorizes an action.

Uses only validated snapshot data; no browser scripts or externally loaded assets.
The legacy read-only export remains compatible with its existing consumers.
"""
from html import escape as e
from urllib.parse import urlencode
from .action_center_view import _validate_snapshot
from .workspace_style import CSS
from .workspace_brand import SYMBOL

TEXT = {
 'pl': {'title':'Centrum decyzji','queue':'Kolejka spraw','needs_review':'Do przejrzenia','blocked':'Zablokowane','waiting':'Oczekujące','search':'Szukaj firmy, osoby, domeny…','find':'Szukaj','context':'Kontekst i audyt','reason':'Uzasadnienie zadania','sources':'Źródła i kontekst','offer':'Dopasowanie oferty Indavio','missing_offer':'Brak zapisanej oceny dopasowania oferty.','no_sources':'Brak zapisanych źródeł.','from':'Od','to':'Do','subject':'Temat','unknown_company':'Firma nieznana','unknown_contact':'Kontakt nieznany','empty':'Brak spraw dla wybranych filtrów.','empty_search':'Brak wyników dla podanej frazy.','empty_state':'Brak spraw w tym stanie.','no_message':'Brak wiadomości do podglądu.','block':'Powód blokady','decision':'Decyzja właściciela','approve':'Zatwierdź wersję','changes':'Poproś o poprawki','reject':'Odrzuć wersję','comment':'Komentarz do decyzji (opcjonalnie)','notice':'Dane testowe. Zatwierdzasz dokładną wersję wiadomości; zapis decyzji nie uruchamia wysyłki.','readonly':'Ta sprawa nie ma dostępnej decyzji dla tej wersji.','back':'Wróć do kolejki','state_time':'Stan na','saved':'Zapisano decyzję. Nie uruchomiono wysyłki.','review':'Weryfikacja wiadomości','reply_review':'Weryfikacja odpowiedzi','dispatch_exception':'Wyjaśnienie wysyłki','research_review':'Weryfikacja researchu'},
 'en': {'title':'Decision center','queue':'Case queue','needs_review':'To review','blocked':'Blocked','waiting':'Waiting','search':'Search company, person, domain…','find':'Search','context':'Context and audit','reason':'Task rationale','sources':'Sources and context','offer':'Indavio offer fit','missing_offer':'No offer-fit assessment recorded.','no_sources':'No sources recorded.','from':'From','to':'To','subject':'Subject','unknown_company':'Unknown company','unknown_contact':'Unknown contact','empty':'No cases match these filters.','empty_search':'No results found for this query.','empty_state':'No cases in this state.','no_message':'No message to preview.','block':'Block reason','decision':'Owner decision','approve':'Approve version','changes':'Request changes','reject':'Reject version','comment':'Decision comment (optional)','notice':'Test data. You approve the exact message version; recording a decision does not send email.','readonly':'No decision is available for this case and version.','back':'Back to queue','state_time':'As of','saved':'Decision recorded. No email was sent.','review':'Message review','reply_review':'Reply review','dispatch_exception':'Dispatch exception','research_review':'Research review'}
}
STATES=('needs_review','blocked','waiting')
EXTRA_CSS='''
body{height:auto;min-height:100vh;overflow:auto}header{gap:16px;flex-wrap:wrap}.brand-logo svg{width:30px;height:30px}.nav-tabs{background:transparent}.workspace{display:grid;grid-template-columns:340px minmax(0,1fr);overflow:visible;align-items:start}.col-queue{position:sticky;top:0;max-height:100vh;min-width:0}.queue-list{min-height:140px}.queue-card{display:block;text-decoration:none;color:inherit;min-height:80px}.queue-card.active{border-left:3px solid #2348FF}.queue-filters{flex-wrap:wrap}.filter-btn{display:flex;align-items:center;justify-content:center;min-height:44px;padding:8px 4px;text-decoration:none}.search-input{min-width:0;min-height:44px}.queue-search{display:flex;gap:6px}.queue-search button{padding:8px;min-height:44px;border:1px solid #CBD5E1;border-radius:6px;background:white}.detail-layout{display:grid;grid-template-columns:minmax(0,1fr) 380px;min-width:0}.col-center,.col-context{min-width:0;overflow:visible}.col-center{padding:24px;gap:18px}.col-context{min-height:calc(100vh - 100px)}.email-body{font-family:inherit;margin:0;white-space:pre-wrap;overflow-wrap:anywhere;word-break:normal;max-height:none;overflow:visible}.meta-val,.ag-val,.c-text,.ih-sub,.qc-company,.qc-contact{overflow-wrap:anywhere}.meta-row{grid-template-columns:60px minmax(0,1fr)}.email-sheet{flex:none}.audit-grid{grid-template-columns:90px minmax(0,1fr)}.source-chip{color:#334155}.btn-act{min-height:44px}.decision-banner textarea{display:block;width:100%;font:inherit;padding:10px;margin:8px 0 14px;border:1px solid #CBD5E1;border-radius:6px}.decision-banner label{font-size:13px}.readonly-banner{padding:10px 28px;background:#EFF6FF;color:#334155;font-size:13px;border-bottom:1px solid #E2E8F0}.notice{padding:14px 28px;background:#ECFDF5}.empty-state{padding:40px;color:#64748B}.back-link{display:none}.lang-btn{text-decoration:none;min-height:44px;display:flex;align-items:center}.c-label,.db-label{font-family:IndavioVGA,ui-monospace,monospace;font-weight:400;font-size:14px;letter-spacing:0.01em}a:focus-visible,button:focus-visible,input:focus-visible,textarea:focus-visible{outline:3px solid #2348FF;outline-offset:3px}.db-desc{line-height:1.5}.meta-lbl,.ag-lbl{color:#64748B}.decision-banner{position:sticky;top:12px;z-index:10}.block-notice{border-left:4px solid #B42318;background:#FFF4F2}.ag-val{word-break:break-all}.item-header h1{font-size:22px}.search-label{position:absolute;width:1px;height:1px;overflow:hidden;clip-path:inset(50%)}
@media(max-width:1399px){.workspace{grid-template-columns:300px minmax(0,1fr)}.detail-layout{grid-template-columns:minmax(0,1fr) 300px}.col-center,.col-context{padding:18px}.header-right{gap:8px}}
@media(max-width:1099px){.workspace{grid-template-columns:280px minmax(0,1fr)}.detail-layout{grid-template-columns:minmax(0,1fr)}.col-context{display:flex;min-height:0;border-left:0;border-top:1px solid #E2E8F0}}
@media(max-width:699px){.decision-banner{position:static}header{padding:12px 16px}.brand-sub{display:none}.workspace{display:block}.col-queue{position:static;max-height:none;border-right:0}.queue-list{max-height:270px;overflow-y:auto}.detail-layout{display:block}.col-center,.col-context{padding:16px}.back-link{display:block;color:#2348FF;min-height:44px}.readonly-banner{padding:12px 16px}.header-right{width:100%;justify-content:space-between}.item-header,.decision-banner{padding:16px}.email-meta,.email-body{padding:16px}.db-actions{align-items:stretch;flex-direction:column}.btn-act{width:100%}.qc-header{gap:8px}.nav-tabs{display:none}}
'''

def render_workspace(snapshot, *, lang='pl', state='needs_review', query='', selected=None,
                     decision_renderer=None, notice=None, navigation=False):
    _validate_snapshot(snapshot)
    if lang not in TEXT or state not in STATES or type(query) is not str or len(query)>200:
        raise ValueError('invalid_workspace_options')
    t=TEXT[lang]
    items=snapshot['items']
    counts={s:sum(i['state']==s for i in items) for s in STATES}
    matches=[i for i in items if i['state']==state and query.casefold() in ' '.join(i[k] or '' for k in ('company_name','company_domain','contact_name')).casefold()]
    active=next((i for i in matches if i['task_id']==selected),matches[0] if matches else None)
    def url(**changes):
        values={'lang':lang,'state':state}
        if query: values['q']=query
        if active: values['item']=active['task_id']
        values.update(changes)
        return '/?'+e(urlencode({k:v for k,v in values.items() if v is not None}),quote=True)
    b=['<!DOCTYPE html>',f'<html lang="{lang}"><head><!-- Font: WebPlus IBM VGA 8x16 by VileR, unmodified; CC BY-SA 4.0 https://creativecommons.org/licenses/by-sa/4.0/ --><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">',f'<title>{t["title"]} — Indavio</title>',f'<style>{CSS}\n{EXTRA_CSS}</style></head><body>',
       '<header><div class="brand-wrap"><div class="brand-logo">'+SYMBOL+'<span>INDAVIO</span></div><span class="brand-sub">/ bd workspace</span></div>',f'<nav class="nav-tabs" aria-label="{t["title"]}"><span class="nav-tab active">{t["title"]}</span></nav><div class="header-right">',f'<span>{t["state_time"]}: <time>{e(snapshot["generated_at"])}</time></span>']
    if navigation:
        b.append('<nav class="lang-switcher" aria-label="Language">'+''.join(f'<a class="lang-btn {"active" if lang==v else ""}" href="{url(lang=v)}" lang="{v}" aria-current="{"page" if lang==v else "false"}">{v.upper()}</a>' for v in ('pl','en'))+'</nav>')
    b.extend(['</div></header>',f'<div class="readonly-banner">{t["notice"]}</div>'])
    if notice: b.append(f'<p class="notice" role="status" aria-live="polite">{e(t["saved"] if notice=="decision_saved" else notice)}</p>')
    b.append(f'<main class="workspace"><aside class="col-queue" id="queue" aria-label="{t["queue"]}"><nav class="queue-filters" aria-label="{t["queue"]}">')
    for s in STATES:
        label=f'{t[s]} ({counts[s]})'
        b.append(f'<a class="filter-btn {"active" if s==state else ""}" aria-current="{"page" if s==state else "false"}" href="{url(state=s,item=None)}">{label}</a>' if navigation else f'<span class="filter-btn">{label}</span>')
    b.append('</nav>')
    if navigation:
        b.append(f'<form class="queue-search" method="get" action="/"><input type="hidden" name="lang" value="{lang}"><input type="hidden" name="state" value="{state}"><label class="search-label" for="q">{t["search"]}</label><input class="search-input" type="search" id="q" name="q" maxlength="200" placeholder="{t["search"]}" value="{e(query,quote=True)}"><button type="submit">{t["find"]}</button></form>')
    b.append('<ul class="queue-list">')
    for i in matches:
        selected_now=i is active
        content=f'<div class="qc-header"><span class="qc-company">{e(i["company_name"] or t["unknown_company"])}</span></div><div class="qc-contact">{e(i["contact_name"] or t["unknown_contact"])}</div><div class="qc-contact">{e(i["company_domain"] or "")}</div>'
        b.append('<li>'+ (f'<a class="queue-card {"active" if selected_now else ""}" href="{url(item=i["task_id"])}#detail" {"aria-current=\"true\"" if selected_now else ""}>{content}</a>' if navigation else f'<div class="queue-card">{content}</div>')+'</li>')
    b.append('</ul></aside>')
    if active is None:
        b.append(f'<section class="empty-state">{t["empty_search"] if query else t["empty_state"]}</section>')
    else:
        i=active; m=i['message']
        b.append(f'<article class="detail-layout" id="detail"><section class="col-center" aria-label="{t["title"]}"><a class="back-link" href="#queue">{t["back"]}</a>')
        b.append(f'<div class="item-header"><h1>{e(i["company_name"] or t["unknown_company"])}</h1><div class="ih-sub">{e(i["company_domain"] or "")} · {e(i["contact_name"] or t["unknown_contact"])}</div><div class="ih-sub">{e(t["review"] if i["category"]=="message_review" else t[i["category"]])} · {t[i["state"]]}</div></div>')
        b.append(f'<div class="decision-banner"><h2 class="db-label">{t["decision"]}</h2><p class="db-desc">{t["notice"]}</p>')
        controls=decision_renderer(i,lang) if decision_renderer else ''
        b.append(controls or f'<p class="c-text">{t["readonly"]}</p>')
        b.append('</div>')
        if i['block_reason']: b.append(f'<div class="c-card block-notice"><h2 class="c-label">{t["block"]}</h2><p class="email-body">{e(i["block_reason"])}</p></div>')
        if m:
            b.append('<section class="email-sheet"><div class="email-meta">')
            for key in ('sender','recipient','subject'):
                label={'sender':'from','recipient':'to','subject':'subject'}[key]
                b.append(f'<div class="meta-row"><span class="meta-lbl">{t[label]}:</span><span class="meta-val">{e(m[key])}</span></div>')
            b.append(f'</div><pre class="email-body">{e(m["body"])}</pre></section>')
        else: b.append(f'<p>{t["no_message"]}</p>')
        b.append(f'</section><aside class="col-context" aria-label="{t["context"]}"><h2 class="pane-heading">{t["context"]}</h2><section class="c-card"><h3 class="c-label">{t["reason"]}</h3><div class="c-text" style="white-space:pre-wrap">{e(i["reason"])}</div></section><section class="c-card"><h3 class="c-label">{t["sources"]}</h3>')
        for src in i['sources']: b.append(f'<div class="source-chip">{e(src["reference"])}</div><p class="c-text" style="white-space:pre-wrap">{e(src["note"])}</p>')
        if not i['sources']: b.append(f'<p class="c-text">{t["no_sources"]}</p>')
        b.append(f'</section><section class="c-card"><h3 class="c-label">{t["offer"]}</h3><p class="c-text">{t["missing_offer"]}</p></section><section class="c-card"><h3 class="c-label">Audit · SHA-256</h3><dl class="audit-grid">')
        audit={'task_id':i['task_id'],'task_version':i['task_version']}
        if m: audit.update(message_id=m['message_id'],version=m['version'],digest=m['digest'])
        for key,value in audit.items(): b.append(f'<dt class="ag-lbl">{key}</dt><dd class="ag-val">{e(str(value))}</dd>')
        b.append('</dl></section></aside></article>')
    b.append('</main></body></html>')
    return ''.join(b)
