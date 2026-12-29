"""Read-only projection of existing Core/BD records into the Action Center view.

No new task model or decision authority. The current schema is synthetic-only.
One repeatable-read transaction keeps task/version/company data consistent.
"""

from ..core import utc_datetime
from ..db import connect
from .action_center_view import SnapshotValidationError, render_action_center
from .service import digest, now


class ActionCenterProjectionError(ValueError):
    """Safe error code; no private message data in the exception."""


_KINDS = ['message_approval', 'reply_followup', 'blocked', 'revision_requested']
_APPROVAL_LABELS = {'approved': 'zaakceptowana', 'rejected': 'odrzucona', 'pending': 'oczekuje na decyzję'}
_DISPATCH_LABELS = {
    'prepared': 'przygotowana do próby', 'dispatching': 'próba w toku',
    'uncertain': 'wynik niepewny', 'simulated_accepted': 'symulator przyjął zlecenie',
    'simulated_sent': 'wysyłka zasymulowana', 'cancelled': 'anulowana',
    'confirmed_not_sent': 'potwierdzono brak wysyłki', 'failed': 'błąd symulacji', 'pending': 'oczekuje',
}
_INTENT_LABELS = {
    'interested': 'zainteresowanie', 'negative': 'odmowa', 'opt_out': 'rezygnacja z kontaktu',
    'out_of_office': 'nieobecność', 'ambiguous': 'niejasna odpowiedź', 'bounce': 'niedoręczenie',
}
_BLOCK_LABELS = {
    'submission_outcome_unknown': 'Wynik próby wysyłki jest niepewny. Wymaga uzgodnienia; nie ponawiaj wysyłki.',
    'worker_outcome_unknown': 'Proces przerwał pracę przed zapisaniem wyniku. Wymagane sprawdzenie stanu próby.',
    'stop_raced_with_submission': 'Kontakt zatrzymano podczas wykonywania próby. Trzeba sprawdzić jej wynik.',
    'late_receipt_conflict': 'Spóźnione potwierdzenie jest sprzeczne z wcześniejszym wynikiem. Wymaga wyjaśnienia.',
    'missing_stale_or_revoked_approval': 'Brakuje aktualnej zgody na tę wersję wiadomości.',
    'unknown_failed_or_expired_eligibility': 'Wymagane sprawdzenia kontaktu są niepełne lub straciły ważność.',
}


def _snippet(text, limit=4000):
    if not isinstance(text, str) or not text.strip():
        return 'Brak dodatkowego opisu w zapisanym zadaniu.'
    if len(text) <= limit:
        return text
    suffix = '\n[Podgląd skrócony; pełna treść pozostaje w zadaniu.]'
    return text[:limit - len(suffix)] + suffix


class ActionCenter:
    def __init__(self, bd):
        self.bd = bd

    def review_context(self, actor, *, generated_at=None):
        self.bd._owner(actor)
        captured = utc_datetime(generated_at) if generated_at is not None else now()
        if captured is None:
            raise ActionCenterProjectionError('invalid_snapshot_time')
        with connect(self.bd.database_url) as conn:
            conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
            rows = conn.execute('''SELECT t.id AS task_id,t.version AS task_version,t.status,t.approval,
                    t.title,t.description,t.result,t.evidence,a.company_id,a.kind,a.source,a.action_key,
                    c.name AS company_name,c.domain AS company_domain,
                    v.message_id,v.version AS message_version,v.payload,v.digest,
                    p.name AS contact_name,m.status AS message_status,o.status AS dispatch_status
                FROM tasks t LEFT JOIN bd_actions a ON a.task_id=t.id
                LEFT JOIN bd_companies c ON c.id=a.company_id
                LEFT JOIN bd_message_versions v ON v.task_id=t.id OR
                    (a.kind='blocked' AND (a.action_key LIKE 'dispatch:%%' OR a.action_key LIKE 'send-blocked:%%')
                     AND v.message_id::text=split_part(a.action_key,':',2)
                     AND v.version::text=split_part(a.action_key,':',3))
                LEFT JOIN bd_messages m ON m.id=v.message_id OR
                    (v.message_id IS NULL AND m.id::text=a.source->>'message_id' AND m.company_id=a.company_id)
                LEFT JOIN bd_contacts p ON
                    (v.payload IS NOT NULL AND p.id::text=v.payload->>'contact_id' AND p.company_id=a.company_id)
                    OR (v.payload IS NULL AND p.id=m.contact_id)
                LEFT JOIN bd_outbox o ON o.message_id=v.message_id AND o.version=v.version
                WHERE t.status NOT IN ('done','cancelled')
                    AND (a.kind=ANY(%s) OR t.owner_agent_id='bd-sweep')
                ORDER BY t.created_at,t.id LIMIT 101''', (_KINDS,)).fetchall()
            if len(rows) > 100:
                raise ActionCenterProjectionError('snapshot_item_limit_exceeded')
            items, reviewable = [], set()
            for row in rows:
                if row['company_domain'] and not row['company_domain'].endswith('.invalid'):
                    raise ActionCenterProjectionError('live_record_not_supported')
                payload = row['payload']
                message = None
                if payload is not None:
                    if (not isinstance(payload, dict) or payload.get('synthetic') is not True
                            or digest(payload) != row['digest']
                            or payload.get('message_id') != str(row['message_id'])
                            or payload.get('company_id') != str(row['company_id'])
                            or payload.get('version') != row['message_version']):
                        raise ActionCenterProjectionError('message_snapshot_mismatch')
                    if row['kind'] == 'message_approval' and row['result'] != payload:
                        raise ActionCenterProjectionError('approval_task_snapshot_mismatch')
                    try:
                        message = {key: payload[key] for key in ('sender', 'recipient', 'subject', 'body')}
                    except KeyError:
                        raise ActionCenterProjectionError('incomplete_message_snapshot') from None
                    message.update(message_id=str(row['message_id']), version=row['message_version'], digest=row['digest'])
                source = row['source'] if isinstance(row['source'], dict) else {}
                if row['kind'] == 'message_approval':
                    category = 'message_review'
                    reason = ('Sprawdź dokładną treść, odbiorcę i nadawcę przygotowanej wiadomości.'
                              if row['approval'] == 'pending' else
                              f"Decyzja dla tej wersji: {_APPROVAL_LABELS.get(row['approval'], row['approval'])}. "
                              f"Stan wykonania: {_DISPATCH_LABELS.get(row['dispatch_status'], 'brak próby')}.")
                elif row['kind'] == 'reply_followup':
                    category = 'reply_review'
                    reason = _snippet('Otrzymano odpowiedź. Zapisane oznaczenie: '
                                      + _INTENT_LABELS.get(source.get('intent'), 'nieznane') + '\n\n'
                                      + str(source.get('text', 'Brak treści w zadaniu.')))
                elif row['kind'] == 'blocked' and (row['action_key'] or '').startswith(('dispatch:', 'send-blocked:')):
                    category = 'dispatch_exception'
                    reason = 'Wyjaśnij wynik lub blokadę zapisanej próby wysyłki. To zadanie nie zatwierdza ponowienia.'
                elif row['kind'] == 'revision_requested':
                    category = 'message_review'
                    reason = _snippet('Poproszono o zmianę wiadomości.\n' + str(source.get('reason', '')))
                else:
                    category = 'research_review'
                    reason = ('Automatyczny research lub import wyniku. Ten etap nie wymaga zatwierdzenia kontaktu.'
                              if row['kind'] is None else _snippet(row['description'] or row['title']))
                state = ('blocked' if row['status'] == 'blocked' else
                         'needs_review' if row['kind'] is not None and row['status'] == 'review'
                         and row['approval'] not in ('approved', 'rejected')
                         else 'waiting')
                code = source.get('reason') if row['kind'] == 'blocked' else None
                block_reason = (_BLOCK_LABELS.get(code, _snippet(row['description'])) if state == 'blocked' else None)
                evidence = []
                if row['company_id']:
                    records = conn.execute('''SELECT evidence FROM bd_research_sources
                        WHERE company_id=%s ORDER BY captured_at DESC,task_id LIMIT 1''', (row['company_id'],)).fetchall()
                    for record in records:
                        evidence.extend(record['evidence'])
                evidence.extend(row['evidence'] or [])
                if isinstance(source.get('source'), str):
                    evidence.append({'reference': source['source'], 'note': 'Źródło zapisanej odpowiedzi.'})
                sources, seen = [], set()
                for entry in evidence:
                    if not isinstance(entry, dict):
                        raise ActionCenterProjectionError('invalid_evidence')
                    ref, note = entry.get('reference'), entry.get('note')
                    if not isinstance(ref, str) or not isinstance(note, str):
                        raise ActionCenterProjectionError('invalid_evidence')
                    if (ref, note) not in seen:
                        sources.append({'reference': ref, 'note': note})
                        seen.add((ref, note))
                # Never silently discard source provenance or pending work.
                if len(sources) > 20:
                    raise ActionCenterProjectionError('snapshot_source_limit_exceeded')
                items.append({
                    'task_id': str(row['task_id']), 'task_version': row['task_version'],
                    'category': category, 'state': state,
                    'company_name': row['company_name'], 'company_domain': row['company_domain'],
                    'contact_name': row['contact_name'], 'reason': reason, 'message': message,
                    'sources': sources, 'block_reason': block_reason,
                })
                if (row['kind'] == 'message_approval' and state == 'needs_review'
                        and payload is not None and payload.get('action') == 'email.simulate_send'):
                    reviewable.add(str(row['task_id']))
        return ({'schema_version': 'action-center-view-1', 'generated_at': captured.isoformat(timespec='seconds'),
                 'mode': 'synthetic', 'items': items}, reviewable)

    def snapshot(self, actor, *, generated_at=None):
        return self.review_context(actor, generated_at=generated_at)[0]

    def render(self, actor, *, generated_at=None):
        snapshot = self.snapshot(actor, generated_at=generated_at)
        try:
            return snapshot, render_action_center(snapshot)
        except SnapshotValidationError as exc:
            raise ActionCenterProjectionError('view_' + exc.code.lower()) from None
