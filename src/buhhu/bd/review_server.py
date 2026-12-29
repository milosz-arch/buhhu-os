"""Capability-protected loopback UI for the existing synthetic BD decisions.

Only the OS owner with the private startup URL can establish a session. No
unauthenticated read, public binding, live send, scheduler or model invocation.
Review controls use the existing snapshot-bound Core bridge on every POST.
"""

import argparse
from hmac import compare_digest
from html import escape
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
from threading import Lock
from urllib.parse import parse_qs, urlencode, urlsplit

from ..core import Actor, Conflict, Forbidden, InvalidInput
from .action_center import ActionCenter
from .decision_workspace import render_workspace, TEXT
from .review_actions import submit_message_review
from .service import BDService
from .apollo_draft_reviews import ApolloDraftReviews
from .apollo_send_attempts import ApolloSendAttempts
from .apollo_send_grants import ApolloSendGrants
from .apollo_workspace_view import render_apollo_review
from .apollo_operations_view import (render_apollo_finish, render_apollo_reply, render_crm_history, render_finish_list,
    render_open_cases, render_outreach_form, render_outreach_result, render_recipient_form, render_recipient_reconcile,
    render_recipient_result, render_reply_list, render_reply_refresh, render_reply_sequences, render_review_queue,
    render_sweep_detail, render_sweep_list)
from ..core import NotFound


COOKIE = 'indavio_review'
_REASONS = {'approve': 'Founder zatwierdził dokładną wersję w Centrum decyzji.',
            'reject': 'Founder odrzucił wersję w Centrum decyzji.',
            'changes_requested': 'Founder poprosił o poprawki w Centrum decyzji.'}


def _same_token(supplied, expected):
    return isinstance(supplied, str) and supplied.isascii() and compare_digest(supplied, expected)


def render_review_document(snapshot, reviewable, csrf, *, notice=None, lang='pl',
                           state='needs_review', query='', selected=None, navigation=False):
    def decision(item, language):
        message = item['message']
        if (item['task_id'] not in reviewable or item['state'] != 'needs_review'
                or item['category'] != 'message_review' or message is None):
            return ''
        t = TEXT[language]
        fields = {'csrf': csrf, 'task_id': item['task_id'], 'task_version': str(item['task_version']),
                  'message_id': message['message_id'], 'message_version': str(message['version']),
                  'message_digest': message['digest']}
        hidden = ''.join(f'<input type="hidden" name="{key}" value="{escape(value, quote=True)}">'
                         for key, value in fields.items())
        action = '/decision' if language == 'pl' else '/decision?lang=en'
        form = (f'<form method="post" action="{action}">' + hidden
                + f'<label for="reason-{item["task_id"]}">{t["comment"]}</label>'
                + f'<textarea name="reason" maxlength="4000" rows="2" id="reason-{item["task_id"]}"></textarea>'
                + '<div class="db-actions">')
        for value, label, style in [('approve','approve','btn-approve'),
                                     ('changes_requested','changes','btn-revisions'),('reject','reject','btn-reject')]:
            form += f'<button class="btn-act {style}" name="decision" value="{value}">{t[label]}</button>'
        return form + '</div></form>'
    return render_workspace(snapshot, lang=lang, state=state, query=query, selected=selected,
                            decision_renderer=decision, notice=notice, navigation=navigation)


class ReviewServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, bd, *, port=0, projection=None, submit=None, apollo_executor=None):
        self.bd = bd
        self.apollo_executor = apollo_executor
        self.apollo_reviews = ApolloDraftReviews(bd.tasks) if hasattr(bd, "tasks") else None
        self.owner = Actor(bd.owner_id, 'human')
        self.projection = projection or ActionCenter(bd)
        self.submit = submit or submit_message_review
        self.bootstrap_token = secrets.token_urlsafe(32)
        self.session_token = secrets.token_urlsafe(32)
        self.csrf_token = secrets.token_urlsafe(32)
        self.bootstrap_used = False
        self.flash = None
        self.guard = Lock()
        super().__init__(('127.0.0.1', port), ReviewHandler)

    @property
    def origin(self):
        return 'http://127.0.0.1:' + str(self.server_address[1])

    @property
    def access_url(self):
        return self.origin + '/?' + urlencode({'access': self.bootstrap_token})

    def handle_error(self, request, client_address):
        pass  # No request headers, credentials or private form data in stderr.


class ReviewHandler(BaseHTTPRequestHandler):
    server_version = 'IndavioReview'
    sys_version = ''

    def log_message(self, *args):
        pass  # Request URLs/headers can contain private capability values.

    def setup(self):
        super().setup()
        self.connection.settimeout(10)

    def _reply(self, status, document='', *, cookie=None, redirect=None):
        body = document.encode('utf-8')
        self.send_response(status)
        for key, value in {
            'Content-Type': 'text/html; charset=utf-8', 'Content-Length': str(len(body)),
            'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff',
            # no-referrer serializes form POST Origin as null in browsers.
            # same-origin preserves our own Origin while disclosing nothing to
            # other origins; Origin/CSRF checks remain strict.
            'Referrer-Policy': 'same-origin',
            'Content-Security-Policy': "default-src 'none'; style-src 'unsafe-inline'; font-src data:; form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
        }.items():
            self.send_header(key, value)
        if cookie:
            self.send_header('Set-Cookie', cookie)
        if redirect:
            self.send_header('Location', redirect)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _error(self, status, message):
        # Translate fixed UI errors only; never translate stored business content.
        english = {
            'Brak dostępu.': 'Access denied.',
            'Nieprawidłowy adres.': 'Invalid address.',
            'Nie znaleziono widoku.': 'View not found.',
            'Otwórz prywatny adres startowy z lokalnej aplikacji.': 'Open the private startup URL from the local application.',
            'Nie można odczytać aktualnych danych. Decyzja nie została wykonana.': 'Could not load current data. No decision was recorded.',
            'Brak dostępu do zapisu decyzji.': 'Access to record decisions denied.',
            'Nie znaleziono akcji.': 'Action not found.',
            'Nieprawidłowe żądanie.': 'Invalid request.',
            'Żądanie jest zbyt duże.': 'Request is too large.',
            'Nieprawidłowy format decyzji.': 'Invalid decision format.',
            'Nieprawidłowa sesja. Odśwież widok.': 'Invalid session. Refresh the view.',
            'Nieprawidłowe dane decyzji.': 'Invalid decision data.',
            'Nie odebrano kompletnego żądania.': 'The complete request was not received.',
            'Brak uprawnienia do tej decyzji.': 'You do not have permission for this decision.',
            'Widok jest nieaktualny lub decyzję już zmieniono. Odśwież przed kolejną decyzją.': 'The view is stale or the decision has changed. Refresh before making another decision.',
            'Nie można potwierdzić zapisu. Odśwież stan przed ponowieniem decyzji.': 'Could not confirm recording. Refresh the current state before retrying.',
        }
        lang = 'en' if 'lang=en' in urlsplit(self.path).query.split('&') else 'pl'
        label = 'Refresh view' if lang == 'en' else 'Odśwież widok'
        text = english.get(message, 'Request could not be completed.') if lang == 'en' else message
        self._reply(status, f'<!DOCTYPE html><html lang="{lang}"><meta charset="utf-8">'
                    '<meta name="viewport" content="width=device-width,initial-scale=1">'
                    '<title>Indavio</title><main><h1>' + str(status) + '</h1><p role="alert">'
                    + escape(text) + f'</p><a href="/?lang={lang}">{label}</a></main></html>')

    def _local(self):
        return (self.client_address[0] == '127.0.0.1'
                and len(self.headers.get_all('Host', [])) == 1
                and self.headers.get('Host') == self.server.origin.removeprefix('http://'))

    def _authorized(self):
        try:
            cookies = SimpleCookie(self.headers.get('Cookie', ''))
            return COOKIE in cookies and _same_token(cookies[COOKIE].value, self.server.session_token)
        except CookieError:
            return False

    def do_GET(self):
        if not self._local():
            return self._error(403, 'Brak dostępu.')
        if len(self.path) > 4096:
            return self._error(400, 'Nieprawidłowy adres.')
        parsed = urlsplit(self.path)
        if parsed.path not in ('/', '/indavio-action-center.html', '/apollo-review', '/apollo-reviews', '/apollo-reply', '/apollo-replies', '/apollo-finish', '/apollo-finishes', '/sweep-research', '/apollo-crm-history', '/apollo-outreach', '/apollo-recipient', '/apollo-cases'):
            return self._error(404, 'Nie znaleziono widoku.')
        try:
            query = parse_qs(parsed.query, keep_blank_values=True, strict_parsing=True, max_num_fields=5, errors='strict')
        except ValueError:
            return self._error(400, 'Nieprawidłowy adres.')
        if 'access' in query:
            if set(query) != {'access'} or len(query['access']) != 1:
                return self._error(400, 'Nieprawidłowy adres.')
            with self.server.guard:
                if self._authorized():
                    return self._reply(303, redirect='/')
                if self.server.bootstrap_used or not _same_token(query['access'][0], self.server.bootstrap_token):
                    return self._error(403, 'Brak dostępu.')
                self.server.bootstrap_used = True
            cookie = f'{COOKIE}={self.server.session_token}; HttpOnly; SameSite=Strict; Path=/'
            return self._reply(303, cookie=cookie, redirect='/')
        if not self._authorized():
            return self._error(403, 'Otwórz prywatny adres startowy z lokalnej aplikacji.')
        if parsed.path == '/apollo-cases':
            executor=self.server.apollo_executor
            if query:return self._error(400,'Nieprawidłowy adres.')
            if executor is None or not callable(getattr(type(executor),'open_cases',None)):
                return self._error(503,'Lista spraw nie jest podłączona.')
            try:return self._reply(200,render_open_cases(executor.open_cases(self.server.owner)))
            except Exception:return self._error(503,'Nie można odczytać listy spraw.')
        if parsed.path == '/apollo-recipient':
            executor=self.server.apollo_executor
            if query:return self._error(400,'Nieprawidłowy adres.')
            if executor is None or not callable(getattr(type(executor),'onboarding_sources',None)):
                return self._error(503,'Dodawanie odbiorcy nie jest podłączone.')
            try:return self._reply(200,render_recipient_form(executor.onboarding_sources(self.server.owner),self.server.csrf_token))
            except Forbidden:return self._error(503,'Dodawanie odbiorcy nie jest podłączone.')
            except Exception:return self._error(503,'Nie można odczytać researchu.')
        if parsed.path == '/apollo-outreach':
            executor=self.server.apollo_executor
            if query:return self._error(400,'Nieprawidłowy adres.')
            if executor is None or not callable(getattr(type(executor),'outreach_recipients',None)):
                return self._error(503,'Przygotowanie draftu nie jest podłączone.')
            try:return self._reply(200,render_outreach_form(executor.outreach_recipients(self.server.owner),self.server.csrf_token))
            except Forbidden:return self._error(503,'Przygotowanie draftu nie jest podłączone.')
            except Exception:return self._error(503,'Nie można odczytać odbiorców.')
        if parsed.path == '/apollo-crm-history':
            executor=self.server.apollo_executor
            if query:return self._error(400,'Nieprawidłowy adres.')
            if executor is None or not callable(getattr(type(executor),'crm_history_items',None)):
                return self._error(503,'Historia CRM nie jest podłączona.')
            try:return self._reply(200,render_crm_history(executor.crm_history_items(self.server.owner),self.server.csrf_token))
            except Exception:return self._error(503,'Nie można odczytać historii CRM.')
        if parsed.path == '/sweep-research':
            from .sweep_lab import SweepLabResearch
            try:
                sweep = SweepLabResearch(self.server.bd.tasks)
                if not query:
                    return self._reply(200, render_sweep_list(sweep.recent(self.server.owner)))
                if set(query) != {'task_id'} or len(query['task_id']) != 1:
                    raise InvalidInput('Invalid query')
                return self._reply(200, render_sweep_detail(sweep.get(self.server.owner, query['task_id'][0])))
            except InvalidInput: return self._error(400, 'Nieprawidłowy adres.')
            except NotFound: return self._error(404, 'Nie znaleziono researchu.')
            except Exception: return self._error(503, 'Nie można odczytać researchu.')
        if parsed.path in ('/apollo-finishes','/apollo-finish'):
            executor=self.server.apollo_executor
            if executor is None or not callable(getattr(type(executor),'finish_context',None)):
                return self._error(503,'Obsługa zakończenia sekwencji nie jest podłączona.')
            try:
                if parsed.path=='/apollo-finishes':
                    if query:raise InvalidInput('Invalid query')
                    return self._reply(200,render_finish_list(executor.finish_inbox(self.server.owner)))
                if set(query)!={'request_key'} or len(query['request_key'])!=1:raise InvalidInput('Invalid query')
                context=executor.finish_context(self.server.owner,query['request_key'][0])
                return self._reply(200,render_apollo_finish(context,self.server.csrf_token))
            except InvalidInput:return self._error(400,'Nieprawidłowy cel sekwencji.')
            except Forbidden:return self._error(403,'Brak dostępu do tego celu.')
            except NotFound:return self._error(404,'Nie znaleziono celu.')
            except Conflict:return self._error(409,'Cel zmienił się. Wymagane wyjaśnienie.')
            except Exception:return self._error(503,'Nie można potwierdzić celu sekwencji.')
        if parsed.path in ('/apollo-replies','/apollo-reply'):
            executor=self.server.apollo_executor
            if executor is None or not callable(getattr(type(executor),'reply_preview',None)):
                return self._error(503,'Obsługa odpowiedzi nie jest podłączona.')
            try:
                if parsed.path=='/apollo-replies':
                    if query:raise InvalidInput('Invalid query')
                    return self._reply(200,render_reply_list(executor.reply_inbox(self.server.owner),self.server.csrf_token,can_refresh=callable(getattr(type(executor),'read_known_threads',None))))
                if set(query)!={'event_key'} or len(query['event_key'])!=1:raise InvalidInput('Invalid query')
                preview=executor.reply_preview(self.server.owner,event_key=query['event_key'][0])
                return self._reply(200,render_apollo_reply(preview,self.server.csrf_token))
            except InvalidInput:return self._error(400,'Nieprawidłowy adres odpowiedzi.')
            except Forbidden:return self._error(403,'Brak dostępu do tej odpowiedzi.')
            except NotFound:return self._error(404,'Nie znaleziono odpowiedzi.')
            except Exception:return self._error(503,'Nie można potwierdzić stanu odpowiedzi.')
        if parsed.path == '/apollo-reviews':
            if query:
                return self._error(400, 'Nieprawidłowy adres.')
            try:
                return self._reply(200, render_review_queue(self.server.apollo_reviews.pending(self.server.owner)))
            except Exception:
                return self._error(503, 'Nie można odczytać aktualnych danych. Decyzja nie została wykonana.')
        if parsed.path == '/apollo-review':
            if set(query) != {'id'} or len(query['id']) != 1:
                return self._error(400, 'Nieprawidłowy adres.')
            try:
                review = self.server.apollo_reviews.get(self.server.owner, query['id'][0])
                try:
                    attempt = ApolloSendAttempts(self.server.bd.tasks).get(self.server.owner, review['review_id'])
                except NotFound:
                    attempt = None
                recipient_status = None
                qualification_context = None
                executor = self.server.apollo_executor
                if attempt is not None and executor is not None and callable(getattr(type(executor),'identity_status',None)):
                    attempt['identity_context']=executor.identity_status(self.server.owner,review['review_id'])
                if executor is not None and callable(getattr(type(executor), 'recipient_status', None)):
                    recipient_status = executor.recipient_status(self.server.owner, review['review_id'])
                    if callable(getattr(type(executor), 'qualification_reviews', None)):
                        try:
                            qualification_context = executor.qualification_reviews().list_for_review(self.server.owner, review['review_id'])
                        except Forbidden:
                            qualification_context = None
                return self._reply(200, render_apollo_review(review, self.server.csrf_token, attempt=attempt, grant=ApolloSendGrants(self.server.bd.tasks).get(self.server.owner, review["review_id"]), execution_enabled=self.server.apollo_executor is not None, send_enabled=self.server.apollo_executor is not None and getattr(self.server.apollo_executor, "send_policy", True) is not None, recipient_status=recipient_status, qualification_context=qualification_context))
            except InvalidInput:
                return self._error(400, 'Nieprawidłowy adres.')
            except Exception:
                return self._error(503, 'Nie można odczytać aktualnych danych. Decyzja nie została wykonana.')
        if (set(query) - {'lang', 'state', 'q', 'item'} or any(len(v) != 1 for v in query.values())):
            return self._error(400, 'Nieprawidłowy adres.')
        lang = query.get('lang', ['pl'])[0]
        state = query.get('state', ['needs_review'])[0]
        search = query.get('q', [''])[0]
        selected = query.get('item', [None])[0]
        if (lang not in ('pl', 'en') or state not in ('needs_review', 'blocked', 'waiting')
                or len(search) > 200 or any(ord(c) < 32 for c in search)
                or (selected is not None and not re.fullmatch(r'[0-9a-fA-F-]{36}', selected))):
            return self._error(400, 'Nieprawidłowy adres.')
        try:
            snapshot, reviewable = self.server.projection.review_context(self.server.owner)
            with self.server.guard:
                notice, self.server.flash = self.server.flash, None
            document = render_review_document(snapshot, reviewable, self.server.csrf_token, notice=notice, lang=lang, state=state, query=search, selected=selected, navigation=True)
            label = 'Apollo draft reviews' if lang == 'en' else 'Drafty Apollo do przeglądu'
            document = document.replace('<main ', '<nav aria-label="Apollo"><a href="/apollo-reviews">' + label + '</a></nav><main ', 1)
            self._reply(200, document)
        except Exception:
            self._error(503, 'Nie można odczytać aktualnych danych. Decyzja nie została wykonana.')

    def do_POST(self):
        if (not self._local() or not self._authorized() or len(self.headers.get_all('Origin', [])) != 1
                or self.headers.get('Origin') != self.server.origin):
            # Drain only a small, explicitly framed rejected body. On Windows,
            # closing a socket with unread bytes can reset it before the client
            # receives the 403. Never accept/process the rejected form.
            sizes = self.headers.get_all('Content-Length', [])
            if (not self.headers.get('Transfer-Encoding') and len(sizes) == 1
                    and re.fullmatch(r'[0-9]{1,5}', sizes[0]) and int(sizes[0]) <= 16384):
                try:
                    self.connection.settimeout(1)
                    self.rfile.read(int(sizes[0]))
                except OSError:
                    pass
            return self._error(403, 'Brak dostępu do zapisu decyzji.')
        if self.path not in ('/decision', '/decision?lang=en', '/apollo-decision', '/apollo-release', '/apollo-execute', '/apollo-qualification', '/apollo-reply-takeover', '/apollo-finish-execute', '/apollo-reply-sequences', '/apollo-reply-finish-prepare', '/apollo-replies-refresh', '/apollo-crm-history', '/apollo-outreach-prepare', '/apollo-recipient-prepare', '/apollo-recipient-reconcile', '/apollo-recipient-activate'):
            return self._error(404, 'Nie znaleziono akcji.')
        decision_lang = 'en' if self.path.endswith('?lang=en') else 'pl'
        lengths = self.headers.get_all('Content-Length', [])
        if (self.headers.get('Transfer-Encoding') or len(lengths) != 1
                or not re.fullmatch(r'[0-9]{1,5}', lengths[0])):
            return self._error(400, 'Nieprawidłowe żądanie.')
        length = int(lengths[0])
        if length > 16384:
            return self._error(413, 'Żądanie jest zbyt duże.')
        if self.headers.get('Content-Type', '').split(';')[0].strip().lower() != 'application/x-www-form-urlencoded':
            return self._error(400, 'Nieprawidłowy format decyzji.')
        try:
            body = self.rfile.read(length)
            if len(body) != length:
                raise ValueError
            values = parse_qs(body.decode('utf-8'), keep_blank_values=True, strict_parsing=True, max_num_fields=8, errors='strict')
            required = {'csrf', 'task_id', 'task_version', 'message_id', 'message_version', 'message_digest', 'decision', 'reason'}
            if self.path == '/apollo-replies-refresh':
                required = {'csrf'}
            if self.path == '/apollo-outreach-prepare':
                required = {'csrf', 'person_sync_key', 'contact_id', 'subject', 'body_html', 'reason', 'retry'}
            if self.path == '/apollo-recipient-prepare':
                required = {'csrf', 'source_task_id', 'email', 'first_name', 'last_name', 'reason'}
            if self.path == '/apollo-recipient-reconcile':
                required = {'csrf', 'request_key'}
            if self.path == '/apollo-recipient-activate':
                required = {'csrf', 'review_id', 'expected_digest', 'reason'}
            if self.path == '/apollo-crm-history':
                required = {'csrf', 'kind', 'source', 'expected_target_sha256'}
            if self.path == '/apollo-reply-sequences':
                required = {'csrf','event_key','expected_fingerprint'}
            if self.path == '/apollo-reply-finish-prepare':
                required = {'csrf','event_key','expected_fingerprint','sequence_id','reason'}
            if self.path == '/apollo-finish-execute':
                required = {'csrf','request_key','expected_target_sha256','operation'}
            if self.path == '/apollo-reply-takeover':
                required = {'csrf','event_key','expected_fingerprint','reason'}
            if self.path == '/apollo-qualification':
                required = {'csrf', 'review_id', 'task_id', 'task_version', 'expected_digest', 'assessment_fingerprint', 'decision', 'reason'}
            if self.path == '/apollo-execute':
                required = {'csrf', 'review_id', 'expected_digest', 'operation'}
            if self.path == '/apollo-release':
                required = {'csrf', 'review_id', 'expected_digest', 'operation', 'expires_at'}
            if self.path == '/apollo-decision':
                required = {'csrf', 'review_id', 'expected_digest', 'decision', 'reason'}
            if set(values) != required or any(len(v) != 1 for v in values.values()):
                raise ValueError
            form = {key: value[0] for key, value in values.items()}
            if not _same_token(form.pop('csrf'), self.server.csrf_token):
                return self._error(403, 'Nieprawidłowa sesja. Odśwież widok.')
            for key in (('task_version',) if self.path == '/apollo-qualification' else (() if self.path in ('/apollo-decision', '/apollo-release', '/apollo-execute', '/apollo-reply-takeover', '/apollo-finish-execute', '/apollo-reply-sequences', '/apollo-reply-finish-prepare', '/apollo-replies-refresh', '/apollo-crm-history', '/apollo-outreach-prepare', '/apollo-recipient-prepare', '/apollo-recipient-reconcile', '/apollo-recipient-activate') else ('task_version', 'message_version'))):
                if not re.fullmatch(r'[1-9][0-9]{0,9}', form[key]) or int(form[key]) > 2147483647:
                    raise ValueError
                form[key] = int(form[key])
            if self.path in ('/apollo-reply-sequences', '/apollo-replies-refresh', '/apollo-recipient-reconcile'):
                pass
            elif self.path in ('/apollo-recipient-prepare', '/apollo-recipient-activate'):
                if not form['reason'].strip() or len(form['reason'])>4000:raise ValueError
            elif self.path == '/apollo-outreach-prepare':
                if form['retry'] not in ('0','1') or not form['reason'].strip() or len(form['reason'])>4000:
                    raise ValueError
                form['retry'] = form['retry'] == '1'
            elif self.path == '/apollo-crm-history':
                if form['kind'] not in ('reply', 'event') or not re.fullmatch(r'[0-9a-f]{64}', form['expected_target_sha256']):
                    raise ValueError
            elif self.path == '/apollo-reply-finish-prepare':
                if not form['reason'].strip() or len(form['reason'])>2000:raise ValueError
            elif self.path == '/apollo-finish-execute':
                if form['operation'] not in ('finish_once','observe'):raise ValueError
            elif self.path == '/apollo-reply-takeover':
                if not form['reason'].strip() or len(form['reason'])>4000:raise ValueError
            elif self.path == '/apollo-execute':
                if form['operation'] not in ('send_once', 'observe'):
                    raise ValueError
            elif self.path == '/apollo-qualification':
                if form['decision'] not in ('accept','reject') or not form['reason'].strip() or len(form['reason'])>4000:
                    raise ValueError
            elif self.path == '/apollo-release':
                if form['operation'] not in ('grant', 'revoke') or len(form['expires_at']) > 100:
                    raise ValueError
            else:
                if form['decision'] not in _REASONS or len(form['reason']) > 4000:
                    raise ValueError
                form['reason'] = form['reason'].strip() or _REASONS[form['decision']]
        except (ValueError, UnicodeError):
            return self._error(400, 'Nieprawidłowe dane decyzji.')
        except OSError:
            return self._error(408, 'Nie odebrano kompletnego żądania.')
        try:
            if self.path == '/apollo-recipient-activate':
                executor=self.server.apollo_executor
                if executor is None or not callable(getattr(type(executor),'activate_recipient',None)):raise Forbidden('Recipient integration unavailable')
                executor.activate_recipient(self.server.owner,**form)
                return self._reply(303,redirect='/apollo-review?'+urlencode({'id':form['review_id']}))
            if self.path == '/apollo-recipient-prepare':
                executor=self.server.apollo_executor
                if executor is None or not callable(getattr(type(executor),'onboard_recipient',None)):raise Forbidden('Recipient onboarding unavailable')
                result=executor.onboard_recipient(self.server.owner,**form)
                if result['status']=='prepared':return self._reply(303,redirect='/apollo-outreach')
                return self._reply(200,render_recipient_result(result,self.server.csrf_token))
            if self.path == '/apollo-recipient-reconcile':
                executor=self.server.apollo_executor
                if executor is None or not callable(getattr(type(executor),'reconcile_recipient',None)):raise Forbidden('Recipient onboarding unavailable')
                return self._reply(200,render_recipient_reconcile(executor.reconcile_recipient(self.server.owner,form['request_key'])))
            if self.path == '/apollo-outreach-prepare':
                executor=self.server.apollo_executor
                if executor is None or not callable(getattr(type(executor),'prepare_outreach',None)):raise Forbidden('Draft intake unavailable')
                result=executor.prepare_outreach(self.server.owner,**form)
                if result['status']=='prepared':
                    return self._reply(303,redirect='/apollo-review?'+urlencode({'id':result['review_id']}))
                return self._reply(200,render_outreach_result(result,form,self.server.csrf_token))
            if self.path == '/apollo-crm-history':
                executor=self.server.apollo_executor
                if executor is None or not callable(getattr(type(executor),'write_crm_history',None)):raise Forbidden('CRM history unavailable')
                executor.write_crm_history(self.server.owner,**form)
                return self._reply(303,redirect='/apollo-crm-history')
            if self.path == '/apollo-replies-refresh':
                executor=self.server.apollo_executor
                if executor is None or not callable(getattr(type(executor),'read_known_threads',None)):raise Forbidden('Reply read unavailable')
                return self._reply(200,render_reply_refresh(executor.read_known_threads(self.server.owner)))
            if self.path == '/apollo-reply-sequences':
                executor=self.server.apollo_executor
                if executor is None or not callable(getattr(type(executor),'reply_sequence_context',None)):raise Forbidden('Sequence read unavailable')
                context=executor.reply_sequence_context(self.server.owner,**form)
                return self._reply(200,render_reply_sequences(context,self.server.csrf_token))
            elif self.path == '/apollo-reply-finish-prepare':
                executor=self.server.apollo_executor
                if executor is None or not callable(getattr(type(executor),'prepare_reply_finish',None)):raise Forbidden('Sequence target unavailable')
                intent=executor.prepare_reply_finish(self.server.owner,**form)
                return self._reply(303,redirect='/apollo-finish?'+urlencode({'request_key':intent['request_key']}))
            elif self.path == '/apollo-finish-execute':
                executor=self.server.apollo_executor
                if executor is None or not callable(getattr(type(executor),'execute_finish',None)):raise Forbidden('Finish execution unavailable')
                executor.execute_finish(self.server.owner,**form)
            elif self.path == '/apollo-reply-takeover':
                executor=self.server.apollo_executor
                if executor is None or not callable(getattr(type(executor),'take_over_reply',None)):raise Forbidden('Reply action unavailable')
                executor.take_over_reply(self.server.owner,**form)
            elif self.path == '/apollo-qualification':
                executor = self.server.apollo_executor
                if executor is None or not callable(getattr(type(executor), 'qualification_reviews', None)):
                    raise Forbidden('Qualification integration unavailable')
                executor.qualification_reviews().decide(self.server.owner, **form)
            elif self.path == '/apollo-execute':
                executor = self.server.apollo_executor
                if executor is None:
                    raise Forbidden('Apollo runtime disabled')
                review = self.server.apollo_reviews.get(self.server.owner, form['review_id'])
                if review['digest'] != form['expected_digest']:
                    raise Conflict('Stale execution review')
                if form['operation'] == 'send_once':
                    executor.run_once(self.server.owner, form['review_id'], expected_digest=form['expected_digest'])
                else:
                    executor.observe(self.server.owner, form['review_id'])
            elif self.path == '/apollo-release':
                grants = ApolloSendGrants(self.server.bd.tasks)
                review = self.server.apollo_reviews.get(self.server.owner, form['review_id'])
                if review['digest'] != form['expected_digest']:
                    raise Conflict('Stale release review')
                if form['operation'] == 'grant':
                    grants.grant(self.server.owner, form['review_id'], expected_digest=form['expected_digest'], expires_at=form['expires_at'])
                else:
                    grants.revoke(self.server.owner, form['review_id'])
            elif self.path == '/apollo-decision':
                self.server.apollo_reviews.decide(self.server.owner, **form)
            else:
                self.server.submit(self.server.bd, self.server.owner, **form)
        except Forbidden:
            return self._error(403, 'Brak uprawnienia do tej decyzji.')
        except Conflict:
            return self._error(409, 'Widok jest nieaktualny lub decyzję już zmieniono. Odśwież przed kolejną decyzją.')
        except InvalidInput:
            return self._error(400, 'Nieprawidłowe dane decyzji.')
        except Exception:
            return self._error(503, 'Nie można potwierdzić zapisu. Odśwież stan przed ponowieniem decyzji.')
        if self.path=='/apollo-finish-execute':
            return self._reply(303,redirect='/apollo-finish?'+urlencode({'request_key':form['request_key']}))
        if self.path=='/apollo-reply-takeover':
            return self._reply(303,redirect='/apollo-reply?'+urlencode({'event_key':form['event_key']}))
        if self.path in ('/apollo-decision', '/apollo-release', '/apollo-execute', '/apollo-qualification'):
            return self._reply(303, redirect='/apollo-review?' + urlencode({'id': form['review_id']}))
        with self.server.guard:
            self.server.flash = 'decision_saved'
        self._reply(303, redirect='/?lang=en' if decision_lang == 'en' else '/')


def main(argv=None):
    parser = argparse.ArgumentParser(description='Local Indavio review UI; Apollo send requires explicit runtime, eligibility and release')
    parser.add_argument('--port', type=int, default=8766)
    parser.add_argument('--access-file')
    parser.add_argument('--apollo-team-id')
    parser.add_argument('--apollo-sender')
    parser.add_argument('--apollo-attio-workspace-id')
    parser.add_argument('--attio-workspace-slug', help='Enable append-only reply history in this verified workspace')
    parser.add_argument('--apollo-user-id', help='Enable exact draft intake for this Apollo user')
    parser.add_argument('--apollo-email-account-id', help='Enable exact draft intake from this Apollo mailbox')
    parser.add_argument('--attio-companies-object-id', help='Enable recipient onboarding for this Attio companies object')
    parser.add_argument('--attio-people-object-id', help='Enable recipient onboarding for this Attio people object')
    args = parser.parse_args(argv)
    if not 0 <= args.port <= 65535 or not os.environ.get('DATABASE_URL'):
        parser.error('Provide DATABASE_URL and a valid local port')
    bd = BDService(os.environ['DATABASE_URL'], owner_id=os.environ.get('BUHHU_OWNER_ID', 'buhhu'))
    executor = None
    if args.attio_workspace_slug and not args.apollo_attio_workspace_id:
        parser.error('CRM reply history requires explicit Attio workspace ID')
    if args.apollo_attio_workspace_id and not (args.apollo_team_id and args.apollo_sender):
        parser.error('Attio policy binding requires Apollo team and sender')
    if bool(args.apollo_team_id) != bool(args.apollo_sender):
        parser.error('Apollo runtime requires explicit team ID and sender together')
    if bool(args.apollo_user_id) != bool(args.apollo_email_account_id):
        parser.error('Draft intake requires explicit Apollo user and mailbox together')
    if args.apollo_user_id and not args.apollo_attio_workspace_id:
        parser.error('Draft intake requires Attio policy binding')
    if bool(args.attio_companies_object_id) != bool(args.attio_people_object_id):
        parser.error('Recipient onboarding requires both Attio object IDs')
    if args.attio_companies_object_id and not args.attio_workspace_slug:
        parser.error('Recipient onboarding requires Attio workspace slug')
    if args.apollo_team_id:
        from .apollo_runtime import ApolloRuntime
        object_ids = dict(companies=args.attio_companies_object_id, people=args.attio_people_object_id) if args.attio_companies_object_id else None
        executor = ApolloRuntime(bd.tasks, expected_email=args.apollo_sender, team_id=args.apollo_team_id, attio_workspace_id=args.apollo_attio_workspace_id, attio_workspace_slug=args.attio_workspace_slug, user_id=args.apollo_user_id, email_account_id=args.apollo_email_account_id, attio_object_ids=object_ids)
    server = ReviewServer(bd, port=args.port, apollo_executor=executor)
    target = Path(args.access_file or ('.local/review-access-' + secrets.token_hex(4) + '.json')).resolve()
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as access:
            access.write(json.dumps({'url': server.access_url}))
    except OSError:
        server.server_close()
        parser.error('Cannot create private access file; existing files are never overwritten')
    print(json.dumps({'origin': server.origin, 'private_access_file': str(target), 'mode': 'apollo_explicit_release' if executor else 'synthetic'}), flush=True)
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        target.unlink(missing_ok=True)




if __name__ == '__main__':
    main()
