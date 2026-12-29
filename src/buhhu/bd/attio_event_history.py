"""Existing send/finish audit events → one durable claim each → append-only CRM history.

Same ledger pattern as AttioReplyHistory: audit events are the execution ledger,
the claim commits before credentials/network, a lost/uncertain write is never
automatically retried. Notes describe the provider status recorded at event
time. They never claim delivery, inbox placement, a global stop or recall.
No new tables, approvals, agents or business stages.
"""
import hashlib
import json

from ..core import Conflict, Forbidden, InvalidInput, NotFound
from ..db import connect
from .apollo_recipient_policy import digest
from .attio_reply_history import NoteLedger

SEND_KINDS = ('apollo_send_outcome', 'apollo_send_observed')
FINISH_KINDS = ('apollo_finish_outcome', 'apollo_finish_late_outcome', 'apollo_finish_read_observed')

_SEND_TEXT = {
    ('apollo_send_outcome', 'accepted'): 'Apollo przyjęło jedno żądanie wysyłki (send_now). '
        'To nie potwierdza dostarczenia ani trafienia do skrzynki odbiorczej.',
    ('apollo_send_outcome', 'uncertain'): 'Wynik jedynego żądania wysyłki jest niepewny. '
        'Buhhu nie ponowiło wysyłki.',
    ('apollo_send_outcome', 'held'): 'Wysyłka wstrzymana przed żądaniem send_now '
        '(zmiana lub błąd odczytu draftu, zgoda albo kwalifikacja). Buhhu nie wysłało tej wiadomości.',
    ('apollo_send_observed', 'completed'): 'Apollo raportuje status completed. '
        'To nie potwierdza dostarczenia ani trafienia do skrzynki odbiorczej.',
    ('apollo_send_observed', 'failed'): 'Apollo raportuje status failed.',
}
_FINISH_TEXT = {
    'requested': 'Wysłano jedno żądanie zakończenia sekwencji (mark_as_finished). '
        'Przyjęcie żądania nie potwierdza zatrzymania ani cofnięcia wiadomości już zakolejkowanych.',
    'uncertain': 'Wynik jedynego żądania zakończenia sekwencji jest niepewny. Buhhu nie ponowiło żądania.',
}
_READ_TEXT = {
    'finished': 'Odczyt Apollo: stan kontaktu w tej sekwencji to finished. Dotyczy wyłącznie '
        'tej sekwencji; nie jest globalnym zatrzymaniem ani cofnięciem wysłanych wiadomości.',
    'active': 'Odczyt Apollo: kontakt jest nadal aktywny w tej sekwencji.',
    'paused': 'Odczyt Apollo: kontakt jest wstrzymany (paused) w tej sekwencji, nie zakończony.',
}


class AttioEventHistory(NoteLedger):
    CLAIM_KIND = 'attio_event_note_claimed'
    OUTCOME_KIND = 'attio_event_note_outcome'
    LOCK_PREFIX = 'attio-event-note:'
    CLAIM_REASON = 'Append-only event history write claimed; never automatically retried'
    OUTCOME_REASON = 'CRM event history write outcome; no sending or stop authority'

    @staticmethod
    def _event_id(value):
        if type(value) is not int or value < 1:
            raise InvalidInput('Invalid source event')
        return value

    def _person(self, conn, review_id):
        """Exact pre-send review binding → verified linked Attio person."""
        binding = conn.execute("""SELECT b.*, r.snapshot, r.digest, r.source_task_id
            FROM apollo_review_recipients b JOIN apollo_draft_reviews r ON r.id=b.review_id
            WHERE b.review_id=%s""", (review_id,)).fetchone()
        if (not binding or binding['review_digest'] != binding['digest']
                or digest(binding['snapshot']) != binding['digest']):
            raise Forbidden('Exact historical recipient binding required')
        controls = conn.execute('SELECT * FROM apollo_recipient_controls WHERE person_sync_key=%s',
            (binding['person_sync_key'],)).fetchone()
        if not controls or str(controls['workspace_id']) != self.policy.workspace_id:
            raise Forbidden('Verified recipient controls required')
        company, person = self.policy._identities(conn, controls['company_sync_key'], binding['person_sync_key'])
        if (str(controls['person_record_id']) != person['receipt']['record_id']
                or person['source_task_id'] != binding['source_task_id']
                or person['natural_key'] != binding['snapshot']['expectation']['recipient']):
            raise Forbidden('Historical recipient identity mismatch')
        return binding, company, person

    def _finish_review(self, conn, intent):
        """Finish intent → its unique recorded owner takeover → exact review.

        The reply-finish request key is recomputed from the takeover evidence,
        so no record is ever matched by name, subject or email alone.
        """
        target = intent['target']
        rows = conn.execute("""SELECT a.details FROM audit_events a
            JOIN inbound_messages i ON i.event_key=a.details->>'event_key'
            WHERE a.kind='apollo_reply_human_takeover' AND a.details->>'workspace_id'=%s
            AND i.task_id=%s ORDER BY a.id LIMIT 2""",
            (self.policy.workspace_id, target['source_task_id'])).fetchall()
        if len(rows) != 1:
            raise Forbidden('Unique recorded takeover required for finish history')
        details = rows[0]['details']
        expected_key = 'reply-finish:' + hashlib.sha256((details['event_key'] + ':' + target['contact_id']
            + ':' + target['sequence_id']).encode()).hexdigest()
        if intent['request_key'] != expected_key:
            raise Forbidden('Finish request is not bound to the recorded takeover')
        return details['review_id']

    def _source(self, conn, event):
        """Return (review_id, title, fact lines) for one supported audit event."""
        kind, details = event['kind'], event['details']
        if kind in SEND_KINDS:
            text = _SEND_TEXT.get((kind, event['next_state']))
            if text is None:
                raise Forbidden('Unsupported send event state')
            review_id = details.get('review_id')
            attempt = conn.execute('SELECT * FROM apollo_send_attempts WHERE review_id=%s',
                (review_id,)).fetchone()
            if not attempt:
                raise Forbidden('Send attempt required')
            return review_id, 'Buhhu BD — wysyłka', [
                'Zdarzenie: ' + text, 'Review: ' + str(review_id),
                'Apollo message: ' + attempt['apollo_message_id']]
        if kind == 'apollo_finish_read_observed':
            request_key = details.get('request_key')
        elif kind == 'apollo_finish_late_outcome':
            request_key = details.get('request_key')
        elif kind == 'apollo_finish_outcome':
            row = conn.execute('SELECT request_key FROM apollo_finish_intents WHERE task_id=%s',
                (event['task_id'],)).fetchone()
            request_key = row['request_key'] if row else None
        else:
            raise Forbidden('Unsupported history event')
        intent = conn.execute('SELECT * FROM apollo_finish_intents WHERE request_key=%s',
            (request_key,)).fetchone()
        if not intent:
            raise Forbidden('Finish intent required')
        if hashlib.sha256(json.dumps(intent['target'], sort_keys=True, separators=(',', ':')).encode()
                ).hexdigest() != intent['target_sha256']:
            raise Conflict('Finish target integrity mismatch')
        if kind == 'apollo_finish_read_observed':
            state = details.get('observed_state')
            if details.get('status') not in ('finished_observed', 'not_finished_observed') or state not in _READ_TEXT:
                # Inconclusive reads are visible locally; they are not CRM history.
                raise Forbidden('Only conclusive scoped reads are recorded')
            text = _READ_TEXT[state]
        elif kind == 'apollo_finish_late_outcome':
            text = _FINISH_TEXT.get(details.get('outcome'))
        else:
            # The outcome event itself carries no status. It is unambiguous only
            # when it is the single outcome of this attempt.
            count = conn.execute("SELECT count(*) AS n FROM audit_events WHERE kind='apollo_finish_outcome' AND task_id=%s",
                (event['task_id'],)).fetchone()['n']
            text = _FINISH_TEXT.get(intent['status']) if count == 1 else None
        if text is None:
            raise Forbidden('Finish outcome is not unambiguous')
        return self._finish_review(conn, intent), 'Buhhu BD — zakończenie sekwencji', [
            'Zdarzenie: ' + text, 'Sekwencja Apollo: ' + intent['target']['sequence_id'],
            'Żądanie: ' + intent['request_key']]

    def _target(self, conn, actor, source_event_id):
        self.tasks._owner(actor)
        event = conn.execute('SELECT * FROM audit_events WHERE id=%s',
            (self._event_id(source_event_id),)).fetchone()
        if not event:
            raise NotFound('Source event not found')
        if event['actor'] != actor.label:
            raise Forbidden('Owner event required')
        review_id, title, facts = self._source(conn, event)
        binding, company, person = self._person(conn, review_id)
        content = '\n'.join(['Historyczny zapis zdarzenia Buhhu BD.'] + facts + [
            'Data zdarzenia: ' + event['recorded_at'].isoformat(),
            'Źródło audytu: ' + str(event['id']),
            'Notatka opisuje stan zapisany w momencie zdarzenia, nie bieżący stan rozmowy.'])
        target = dict(source_event_id=str(event['id']), source_kind=event['kind'],
            workspace_id=self.policy.workspace_id,
            object_ids={'people': str(person['object_id']), 'companies': str(company['object_id'])},
            parent_record_id=person['receipt']['record_id'], expected_email=person['natural_key'],
            title=title, content=content)
        from ..integrations.attio_notes import _arguments
        _arguments(**{key: target[key] for key in ('parent_record_id', 'expected_email', 'title', 'content')})
        return target

    def context(self, actor, *, source_event_id):
        self.tasks._owner(actor)
        with connect(self.tasks.database_url) as conn:
            conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
            return self._context(conn, self._target(conn, actor, source_event_id))

    def source_events(self, actor, *, review_id=None, request_key=None):
        """Local list of supported owner events for one review or finish request."""
        self.tasks._owner(actor)
        if (review_id is None) == (request_key is None):
            raise InvalidInput('Exactly one review or finish request required')
        with connect(self.tasks.database_url) as conn:
            if review_id is not None:
                rows = conn.execute("""SELECT id FROM audit_events WHERE kind = ANY(%s)
                    AND details->>'review_id'=%s AND actor=%s ORDER BY id LIMIT 100""",
                    (list(SEND_KINDS), str(review_id), actor.label)).fetchall()
            else:
                rows = conn.execute("""SELECT a.id FROM audit_events a WHERE a.actor=%s AND (
                    (a.kind IN ('apollo_finish_read_observed','apollo_finish_late_outcome') AND a.details->>'request_key'=%s)
                    OR (a.kind='apollo_finish_outcome' AND a.task_id=(SELECT task_id FROM apollo_finish_intents WHERE request_key=%s)))
                    ORDER BY a.id LIMIT 100""", (actor.label, request_key, request_key)).fetchall()
        return [row['id'] for row in rows]

    def run_once(self, actor, *, source_event_id, expected_target_sha256, writer_factory, retry=False):
        self.tasks._owner(actor)
        self._write(actor, lambda conn: self._target(conn, actor, source_event_id),
                    expected_target_sha256, writer_factory, retry)
        return self.context(actor, source_event_id=source_event_id)

    def record_all(self, actor, *, writer_factory, review_id=None, request_key=None):
        """Claim and write each eligible event once; unsupported events are skipped.

        Used by the runtime after an operation that already committed. Failures
        are reported per event and never affect send/finish state.
        """
        results = []
        for event_id in self.source_events(actor, review_id=review_id, request_key=request_key):
            try:
                context = self.context(actor, source_event_id=event_id)
                if context['status'] == 'not_recorded':
                    context = self.run_once(actor, source_event_id=event_id,
                        expected_target_sha256=context['target_sha256'], writer_factory=writer_factory)
                results.append(dict(source_event_id=event_id, status=context['status']))
            except (Forbidden, NotFound):
                results.append(dict(source_event_id=event_id, status='not_applicable'))
            except Exception:
                results.append(dict(source_event_id=event_id, status='unconfirmed'))
        return results
