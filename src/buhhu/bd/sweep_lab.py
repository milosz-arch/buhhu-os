"""Owner-run Sweep Lab research → existing Core task, receipt and evidence.

Sweep Lab v1.2.1 is a Custom GPT specification, not an API worker. Here the owner
runs the research in Claude Code and records one company assessment per Core
task through a pure adapter that only validates the supplied record. Research
is company context: it creates no contact, qualification, grant or send intent.
Source content is untrusted data, displayed escaped and never followed.
"""
import json
import re
from copy import deepcopy
from datetime import date, datetime, timezone

from ..adapters import AdapterOutput
from ..core import Conflict, Forbidden, InvalidInput, NotFound, task_uuid
from ..db import connect
from .apollo_qualification_reviews import validate_assessment

SCHEMA = 'sweep-lab-research-1'
AGENT = {
    'id': 'sweep-lab', 'name': 'Sweep Lab (owner-run in Claude Code)',
    'department_id': 'business-development', 'version': '1.2.1',
    'capabilities': ['company_research'], 'enabled': True,
    'allowed_actions': ['task.execute', 'task.submit_result'], 'adapter': 'sweep_lab_record',
}
MODES = {'founding_recruiters', 'software_houses', 'consultancies', 'recruitment_jobs',
         'freelance', 'scaleups', 'ai_companies', 'open_source', 'master_sweep', 'single_company'}
RUBRICS = {'founding_v1.1', 'non_founding_v1.2.1'}
TA_STATUS = {'INTERNAL TA CONFIRMED', 'RECRUITING ROLE OPEN', 'EXTERNAL RECRUITING SUPPORT OBSERVED',
             'NO INTERNAL TA IDENTIFIED IN SOURCES CHECKED', 'UNKNOWN'}
CLASSES = {'HIGH PRIORITY', 'STRONG', 'INVESTIGATE', 'DIRECT VACANCY', 'WATCHLIST', 'EXCLUDE',
           'NEEDS VERIFICATION'}
LEAD_TYPES = {'JOB — VERIFIED ACTIVE', 'JOB — THIRD-PARTY ONLY', 'CLIENT — SIGNALLED',
              'CLIENT — HYPOTHESIS'}
FIELDS = {'schema_version', 'mode', 'rubric', 'research_date', 'company', 'domain', 'headquarters',
          'sector', 'funding_stage', 'funding_amount', 'funding_date', 'employee_count',
          'engineering_headcount', 'technical_roles', 'velocity_status', 'internal_ta_status',
          'ta_sources_checked', 'lead_types', 'classification', 'priority_score', 'score_components',
          'verified_facts', 'inferences', 'counterevidence', 'sources', 'gaps', 'next_action'}
ASSESSMENT_FIELDS = {'review_id', 'review_digest', 'person_sync_key', 'checks', 'sources', 'valid_until', 'evidence'}


def _text(value, field, maximum=2000, *, optional=False):
    if value is None and optional:
        return None
    if (type(value) is not str or not value.strip() or len(value) > maximum
            or any((ord(c) < 32 and c != '\n') or ord(c) == 127 for c in value)):
        raise InvalidInput('Invalid Sweep Lab field: ' + field)
    return value


def _count(value, field):
    if value is not None and (type(value) is not int or not 0 <= value <= 1_000_000):
        raise InvalidInput('Invalid Sweep Lab count: ' + field)
    return value


def _url(value, field):
    _text(value, field, 2000)
    if not re.fullmatch(r'https?://[^\s<>"]+', value):
        raise InvalidInput('Sweep Lab source must be an http(s) URL: ' + field)
    return value


def _list(value, field, maximum):
    if type(value) is not list or len(value) > maximum:
        raise InvalidInput('Invalid Sweep Lab list: ' + field)
    return value


def validate_record(record):
    """Return the record unchanged if it satisfies the Sweep Lab output contract."""
    if type(record) is not dict or set(record) != FIELDS:
        raise InvalidInput('Sweep Lab record must contain exactly the contract fields')
    if record['schema_version'] != SCHEMA or record['mode'] not in MODES or record['rubric'] not in RUBRICS:
        raise InvalidInput('Unsupported Sweep Lab schema, mode or rubric')
    try:
        date.fromisoformat(record['research_date'])
    except (TypeError, ValueError):
        raise InvalidInput('Research date must be YYYY-MM-DD') from None
    _text(record['company'], 'company', 200)
    domain = _text(record['domain'], 'domain', 253)
    if domain != domain.lower() or not re.fullmatch(r'(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}', domain):
        raise InvalidInput('Domain must be a lowercase official hostname')
    for key in ('headquarters', 'sector', 'funding_stage', 'funding_amount', 'funding_date', 'next_action'):
        _text(record[key], key, 2000, optional=True)
    for key in ('employee_count', 'engineering_headcount'):
        _count(record[key], key)
    if record['velocity_status'] not in ('NOT_MEASURED', 'MEASURED'):
        raise InvalidInput('Velocity must be NOT_MEASURED or MEASURED')
    if record['internal_ta_status'] not in TA_STATUS or record['classification'] not in CLASSES:
        raise InvalidInput('Unsupported TA status or classification')
    if not set(_list(record['lead_types'], 'lead_types', 4)) <= LEAD_TYPES:
        raise InvalidInput('Unsupported lead type')
    score = record['priority_score']
    if score is not None and (type(score) is not int or not 0 <= score <= 100):
        raise InvalidInput('Priority score must be 0-100 or null')
    components = record['score_components']
    if (type(components) is not dict or len(components) > 12 or any(
            type(k) is not str or len(k) > 100 or (v is not None and (type(v) is not int or not 0 <= v <= 30))
            for k, v in components.items())):
        raise InvalidInput('Score components must map names to 0-30 points or null')
    sources = {}
    for item in _list(record['sources'], 'sources', 100):
        if (type(item) is not dict or set(item) != {'id', 'url', 'publisher', 'source_class', 'observed_at', 'caveat'}
                or type(item['id']) is not str or not re.fullmatch(r'S[0-9]{1,3}', item['id'])
                or item['id'] in sources or item['source_class'] not in (1, 2, 3, 4, 5)):
            raise InvalidInput('Invalid Sweep Lab source entry')
        _url(item['url'], 'source url')
        _text(item['publisher'], 'publisher', 200)
        _text(item['observed_at'], 'observed_at', 40, optional=True)
        _text(item['caveat'], 'caveat', 1000, optional=True)
        sources[item['id']] = item
    if not sources:
        raise InvalidInput('At least one captured source is required')
    for key, sourced in (('verified_facts', True), ('counterevidence', False), ('inferences', False)):
        for claim in _list(record[key], key, 50):
            if type(claim) is not dict or set(claim) != {'text', 'source_ids'}:
                raise InvalidInput('Invalid claim in ' + key)
            _text(claim['text'], key, 2000)
            refs = _list(claim['source_ids'], key + ' sources', 10)
            if (sourced and not refs) or any(r not in sources for r in refs):
                raise InvalidInput('Claim references a missing source in ' + key)
    for role in _list(record['technical_roles'], 'technical_roles', 100):
        if type(role) is not dict or set(role) != {'title', 'location', 'url'}:
            raise InvalidInput('Invalid technical role entry')
        _text(role['title'], 'role title', 300)
        _text(role['location'], 'role location', 300, optional=True)
        _url(role['url'], 'role url')
    for key in ('ta_sources_checked', 'gaps'):
        for item in _list(record[key], key, 30):
            _text(item, key, 1000)
    if len(json.dumps(record, ensure_ascii=False).encode('utf-8')) > 262144:
        raise InvalidInput('Sweep Lab record too large')
    return record


def _canonical(record):
    return json.dumps({'sweep_lab_record': record}, sort_keys=True, ensure_ascii=False, separators=(',', ':'))


def _canonical_assessment(record):
    # Capture time belongs to the recording/execution, not record identity.
    return json.dumps({'recipient_assessment_record': record}, sort_keys=True,
                      ensure_ascii=False, separators=(',', ':'))


def _assessment_output(record):
    """Pure conversion; full shared validation runs before recording and in _load."""
    if type(record) is not dict or set(record) != ASSESSMENT_FIELDS:
        raise InvalidInput('Recipient assessment must contain exactly the contract fields')
    evidence = record['evidence']
    if (type(evidence) is not list or not 1 <= len(evidence) <= 100 or any(
            type(item) is not dict or set(item) != {'reference', 'note'} for item in evidence)):
        raise InvalidInput('Recipient assessment evidence must contain reference and note only')
    proposal = {'schema_version': 'apollo-qualification-1',
                **{key: deepcopy(record[key]) for key in ASSESSMENT_FIELDS - {'evidence'}}}
    captured_at = datetime.now(timezone.utc).isoformat()
    return AdapterOutput(dict(recipient_eligibility=proposal, synthetic=False,
                              contact_authority=False, send_authorized=False),
                         [dict(deepcopy(item), captured_at=captured_at) for item in evidence])


class SweepLabRecord:
    """Pure adapter: validates the owner-supplied record stored in the task."""

    def execute(self, task, *, idempotency_key):
        payload = json.loads(task['description'])
        if type(payload) is dict and set(payload) == {'recipient_assessment_record'}:
            return _assessment_output(payload['recipient_assessment_record'])
        if type(payload) is not dict or set(payload) != {'sweep_lab_record'}:
            raise ValueError('Sweep Lab task must carry exactly one record')
        record = validate_record(payload['sweep_lab_record'])
        evidence = [{'reference': s['url'], 'source_id': s['id'],
                     'note': s['publisher'] + (' — ' + s['caveat'] if s['caveat'] else '')}
                    for s in record['sources']]
        return AdapterOutput({'schema_version': SCHEMA, 'synthetic': False, 'contact_authority': False,
                              'send_authorized': False, 'research': record}, evidence)


class SweepLabResearch:
    def __init__(self, tasks):
        self.tasks = tasks

    def record_assessment(self, actor, record):
        """Record an exact recipient proposal; only the owner can later accept it."""
        self.tasks._owner(actor)
        record = deepcopy(record)
        output = _assessment_output(record)
        description = _canonical_assessment(record)
        with connect(self.tasks.database_url) as conn:
            # Serialize identical imports; Core still owns every mutation.
            conn.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,0))',
                         ('sweep-assessment:' + description,))
            review = conn.execute('SELECT * FROM apollo_draft_reviews WHERE id=%s',
                                  (task_uuid(record['review_id']),)).fetchone()
            if not review:
                raise NotFound('Review not found')
            proposal, references, expiry, person_key = validate_assessment(review, output.result, output.evidence)
            self.tasks._validate_output(output)
            binding = conn.execute('SELECT * FROM apollo_review_recipients WHERE review_id=%s',
                                   (review['id'],)).fetchone()
            if (not binding or binding['review_digest'] != review['digest']
                    or binding['person_sync_key'] != person_key):
                raise Forbidden('Assessment recipient binding differs')
            if not conn.execute('SELECT %s>clock_timestamp() AS fresh', (expiry,)).fetchone()['fresh']:
                raise Forbidden('Expired assessment cannot be recorded')
            core = self.tasks.using(conn)
            core.register_agent(actor, AGENT)
            row = conn.execute("""SELECT id FROM tasks WHERE description=%s AND status<>'cancelled'
                ORDER BY created_at,id LIMIT 1""", (description,)).fetchone()
            task = core.get(row['id']) if row else core.create(actor,
                title='Sweep Lab: recipient assessment', description=description, approval_required=True)
            if task['status'] == 'inbox':
                task = core.assign(actor, task['id'], AGENT['id'], version=task['version'],
                                   reason='Owner-run recipient assessment recorded for review')
            if task['status'] in ('assigned', 'in_progress'):
                core.execute(actor, task['id'])
            task = core.get(task['id'])
            return dict(task_id=str(task['id']), status=task['status'], approval=task['approval'],
                        contact_authority=False, send_authorized=False)

    def record(self, actor, record):
        """Store one validated assessment; replaying the identical record is idempotent."""
        self.tasks._owner(actor)
        description = _canonical(validate_record(record))
        try:
            self.tasks.register_agent(actor, AGENT)
        except Conflict:
            raise Conflict('Existing sweep-lab agent differs from the expected registry entry') from None
        with connect(self.tasks.database_url) as conn:
            row = conn.execute("""SELECT id FROM tasks WHERE description=%s AND status NOT IN ('cancelled')
                ORDER BY created_at LIMIT 1""", (description,)).fetchone()
        if row:
            task = self.tasks.get(row['id'])
        else:
            task = self.tasks.create(actor, title='Sweep Lab: ' + record['company'] + ' (' + record['domain'] + ')',
                                     description=description, approval_required=True)
        # Resume a partially recorded task instead of creating a duplicate.
        if task['status'] == 'inbox':
            task = self.tasks.assign(actor, task['id'], AGENT['id'], version=task['version'],
                                     reason='Owner-run Sweep Lab research recorded for review')
        if task['status'] in ('assigned', 'in_progress'):
            self.tasks.execute(actor, task['id'])
        return self.get(actor, task['id'])

    @staticmethod
    def _view(task, receipt):
        research = receipt['result']['research']
        return dict(task_id=str(task['id']), status=task['status'], approval=task['approval'],
                    company=research['company'], domain=research['domain'],
                    classification=research['classification'], priority_score=research['priority_score'],
                    internal_ta_status=research['internal_ta_status'], research_date=research['research_date'],
                    research=research, evidence=receipt['evidence'], contact_authority=False, send_authorized=False)

    def get(self, actor, task_id):
        self.tasks._owner(actor)
        with connect(self.tasks.database_url) as conn:
            task = conn.execute("SELECT * FROM tasks WHERE id=%s AND owner_agent_id='sweep-lab' AND result ? 'research'",
                                (task_uuid(task_id),)).fetchone()
            if not task:
                raise NotFound('Sweep Lab research not found')
            receipt = conn.execute("SELECT * FROM executions WHERE task_id=%s AND status='succeeded'",
                                   (task['id'],)).fetchone()
            if not receipt or receipt['result'] != task['result'] or receipt['evidence'] != task['evidence']:
                raise Conflict('Sweep Lab research has no consistent successful receipt')
            return self._view(task, receipt)

    def recent(self, actor, *, domain=None):
        """Newest first, at most 100; optionally only one company domain."""
        self.tasks._owner(actor)
        with connect(self.tasks.database_url) as conn:
            rows = conn.execute("""SELECT t.id FROM tasks t JOIN executions e ON e.task_id=t.id
                WHERE t.owner_agent_id='sweep-lab' AND e.status='succeeded' AND t.status<>'cancelled'
                AND t.result ? 'research' AND e.result ? 'research'
                AND (%s::text IS NULL OR t.result->'research'->>'domain'=%s)
                ORDER BY t.updated_at DESC, t.id LIMIT 101""", (domain, domain)).fetchall()
        items = []
        for row in rows[:100]:
            try:
                items.append(self.get(actor, row['id']))
            except Conflict:
                items.append(dict(task_id=str(row['id']), held=True))
        return dict(items=items, has_more=len(rows) > 100)
