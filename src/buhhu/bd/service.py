"""Synthetic business workflow. All domain writes pass through this service.

Company-row locks serialize messages, approvals, suppression and event replay.
Core owns task writes via a caller-owned transaction. All transports are PURE
simulators; connecting a real provider requires a different dispatch design.
"""

from datetime import datetime, timedelta, timezone
import hashlib
import json
import re
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from ..core import Actor, Conflict, ExecutionFailed, Forbidden, InvalidInput, NotFound, TaskService, nonempty, task_uuid, utc_datetime
from ..db import connect
from .adapters import SyntheticMailbox, SyntheticNotifications, personalized_draft
from .research_contract import ResearchValidationError, validate_research_output


CHECKS = frozenset({"identity", "jurisdiction", "lawful_route", "source", "business_relevance",
                    "history", "sender", "language", "freshness"})
SENDER = "founder@buhhu.invalid"
POLICY = "synthetic-bd-1"


def now():
    return datetime.now(timezone.utc)


def wire(value):
    def encode(item):
        if isinstance(item, UUID):
            return str(item)
        if isinstance(item, datetime):
            return item.astimezone(timezone.utc).isoformat()
        raise TypeError("Not JSON data")
    return json.loads(json.dumps(value, default=encode, sort_keys=True, allow_nan=False))


def digest(value):
    return hashlib.sha256(json.dumps(wire(value), sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def synthetic_reference(value):
    value = nonempty(value, "synthetic evidence reference")
    if not re.fullmatch(r"mock://[A-Za-z0-9_./:-]+", value):
        raise InvalidInput("Sprint 1 evidence must use a mock:// reference")
    return value


def domain(value):
    value = nonempty(value, "domain").lower().rstrip(".")
    if value.startswith("www."):
        value = value[4:]
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]{0,180}[a-z0-9])?\.invalid", value):
        raise InvalidInput("Only synthetic .invalid domains are accepted")
    return value


class BDService:
    def __init__(self, database_url, owner_id="buhhu", *, tasks=None, mailbox=None, notifications=None):
        self.database_url = database_url
        self.tasks = tasks or TaskService(database_url, owner_id)
        self.owner_id = self.tasks.owner_id
        self.mailbox = mailbox or SyntheticMailbox()
        self.notifications = notifications or SyntheticNotifications()

    def _owner(self, actor):
        if not isinstance(actor, Actor) or actor != Actor(self.owner_id, "human"):
            raise Forbidden("Only the local human owner may operate the synthetic BD workflow")

    def seed(self, actor):
        self._owner(actor)
        self.tasks.seed(actor)
        for agent_id, dept, adapter, capabilities in (
            ("bd-sweep", "business-development", "bd_sweep", ["synthetic_company_research"]),
            ("crm-guardian", "business-development", "bd_action", ["synthetic_internal_priority"]),
            ("bd-drafter", "business-development", "bd_action", ["synthetic_drafting"]),
            ("ops-intake", "recruitment-operations", "bd_action", ["synthetic_company_intake"]),
        ):
            self.tasks.register_agent(actor, {
                "id": agent_id, "name": f"SYNTHETIC {agent_id}", "department_id": dept,
                "version": "1.0.0", "capabilities": capabilities, "enabled": True,
                "allowed_actions": ["task.execute", "task.submit_result"], "adapter": adapter,
            })
        return {"synthetic": True, "policy": POLICY}

    @staticmethod
    def _company(conn, company_id, *, lock=True):
        row = conn.execute("SELECT * FROM bd_companies WHERE id=%s" + (" FOR UPDATE" if lock else ""),
                           (task_uuid(company_id),)).fetchone()
        if row is None:
            raise NotFound("Company not found")
        return row

    def _contact(self, conn, contact_id):
        row = conn.execute("SELECT * FROM bd_contacts WHERE id=%s", (task_uuid(contact_id),)).fetchone()
        if row is None:
            raise NotFound("Contact not found")
        company = self._company(conn, row["company_id"])
        # Re-read after acquiring the common company lock.
        row = conn.execute("SELECT * FROM bd_contacts WHERE id=%s", (row["id"],)).fetchone()
        return company, row

    def _message(self, conn, message_id, *, version=None):
        row = conn.execute("SELECT * FROM bd_messages WHERE id=%s", (task_uuid(message_id),)).fetchone()
        if row is None:
            raise NotFound("Message not found")
        company = self._company(conn, row["company_id"])
        row = conn.execute("SELECT * FROM bd_messages WHERE id=%s", (row["id"],)).fetchone()
        if version is not None:
            self.tasks._version(version)
            if row["version"] != version:
                raise Conflict("Stale message version")
        submitted = conn.execute("SELECT * FROM bd_message_versions WHERE message_id=%s AND version=%s",
                                 (row["id"], row["version"])).fetchone()
        return company, row, submitted

    @staticmethod
    def _audit(conn, company_id, actor, kind, previous, next_state, reason, **details):
        conn.execute("""INSERT INTO bd_audit
            (company_id,actor,kind,previous_state,next_state,reason,details)
            VALUES (%s,%s,%s,%s,%s,%s,%s)""",
                     (company_id, actor.label, kind, previous, next_state,
                      nonempty(reason, "reason"), Jsonb(wire(details))))

    def _state(self, conn, company, actor, status, reason):
        conn.execute("""UPDATE bd_companies SET status=%s, version=version+1,
            updated_at=clock_timestamp() WHERE id=%s""", (status, company["id"]))
        self._audit(conn, company["id"], actor, "company_state", company["status"], status, reason)

    @staticmethod
    def _event(conn, company_id, event_id, kind, payload):
        event_id = nonempty(event_id, "event_id")
        request_hash = digest(payload)
        inserted = conn.execute("""INSERT INTO bd_events(event_id,company_id,kind,request_hash)
            VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING event_id""",
                                (event_id, company_id, kind, request_hash)).fetchone()
        if inserted:
            return None
        previous = conn.execute("SELECT * FROM bd_events WHERE event_id=%s", (event_id,)).fetchone()
        if previous["company_id"] != company_id or previous["kind"] != kind or previous["request_hash"] != request_hash:
            raise Conflict("Event ID already used for different content or account")
        return previous["response"]

    @staticmethod
    def _finish(conn, event_id, response):
        response = wire(response)
        conn.execute("UPDATE bd_events SET response=%s WHERE event_id=%s", (Jsonb(response), event_id))
        return response

    def _action(self, conn, actor, company_id, key, kind, payload, *, approval=False, department="business-development",
                revision_task=None, reason="Prepare synthetic internal action"):
        previous = conn.execute("SELECT task_id FROM bd_actions WHERE action_key=%s", (key,)).fetchone()
        core = self.tasks.using(conn)
        if previous:
            return core.get(previous["task_id"])
        payload = wire({**payload, "synthetic": True})
        if revision_task:
            old = core.get(revision_task)
            task = core.revise(actor, old["id"], version=old["version"], reason=reason,
                               description=json.dumps(payload))["revision"]
        else:
            task = core.create(actor, title=f"{kind}: SYNTHETIC {company_id}", description=json.dumps(payload),
                               department_id=department, approval_required=approval,
                               due_at=now() + timedelta(hours=24) if approval else None)
        task = core.assign(actor, task["id"], "ops-intake" if department == "recruitment-operations" else "bd-drafter",
                           version=task["version"], reason=reason)
        if kind == "waiting_terms":
            task = core.transition(actor, task["id"], "in_progress", version=task["version"], reason=reason)
            task = core.transition(actor, task["id"], "waiting", version=task["version"], reason="Await explicit synthetic acceptance")
        else:
            core.execute(actor, task["id"])
            task = core.get(task["id"])
        conn.execute("""INSERT INTO bd_actions(task_id,company_id,action_key,kind,owner_id,source)
            VALUES (%s,%s,%s,%s,%s,%s)""",
                     (task["id"], company_id, key, kind, f"human:{self.owner_id}", Jsonb(payload)))
        if approval:
            for channel in ("iphone", "email"):
                conn.execute("""INSERT INTO bd_notifications(id,task_id,channel,preview,target)
                    VALUES (%s,%s,%s,'Buhhu approval requires attention',%s)""",
                             (uuid4(), task["id"], channel, f"buhhu:task:{task['id']}"))
        return task

    def _blocked(self, conn, actor, company_id, key, reason):
        previous = conn.execute("SELECT task_id FROM bd_actions WHERE action_key=%s", (key,)).fetchone()
        if previous:
            return previous["task_id"]
        core = self.tasks.using(conn)
        task = core.create(actor, title="Blocked synthetic BD action", description=reason, approval_required=False)
        task = core.assign(actor, task["id"], "bd-drafter", version=task["version"], reason=reason)
        core.transition(actor, task["id"], "blocked", version=task["version"], reason=reason)
        conn.execute("""INSERT INTO bd_actions VALUES (%s,%s,%s,'blocked',%s,%s)""",
                     (task["id"], company_id, key, f"human:{self.owner_id}", Jsonb({"reason": reason, "synthetic": True})))
        return task["id"]

    def _resolve(self, conn, actor, key, reason):
        record = conn.execute("SELECT task_id FROM bd_actions WHERE action_key=%s", (key,)).fetchone()
        if not record:
            return
        core = self.tasks.using(conn)
        task = core.get(record["task_id"])
        if task["status"] in ("done", "cancelled"):
            return
        if task["status"] == "blocked":
            core.transition(actor, task["id"], "cancelled", version=task["version"], reason=reason)
            return
        if task["status"] == "waiting":
            task = core.transition(actor, task["id"], "in_progress", version=task["version"], reason=reason)
            core.execute(actor, task["id"])
            task = core.get(task["id"])
        core.transition(actor, task["id"], "done", version=task["version"], reason=reason)

    def research(self, actor, fixture_key, *, event_id):
        self._owner(actor)
        if not isinstance(fixture_key, str) or not re.fullmatch(r"[a-z0-9-]{1,50}", fixture_key):
            raise InvalidInput("fixture_key must be 1-50 lowercase letters, digits or hyphens")
        # Separate durable Core execution permits inspection/retry of research
        # failure. Import is a separate idempotent internal operation.
        event_id = nonempty(event_id, "event_id")
        with connect(self.database_url) as conn:
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (f"bd-research:{event_id}",))
            request = conn.execute("SELECT * FROM bd_research_requests WHERE event_id=%s", (event_id,)).fetchone()
            core = self.tasks.using(conn)
            if request:
                if request["fixture_key"] != fixture_key:
                    raise Conflict("Research request ID already used for another fixture")
                task = core.get(request["task_id"])
            else:
                if conn.execute("SELECT 1 FROM bd_events WHERE event_id=%s", (event_id,)).fetchone():
                    raise Conflict("Event ID already used")
                task = core.create(actor, title="Synthetic Sweep company research",
                                   description=json.dumps({"fixture_key": fixture_key}), approval_required=False)
                task = core.assign(actor, task["id"], "bd-sweep", version=task["version"], reason="Run synthetic Sweep fixture")
                conn.execute("INSERT INTO bd_research_requests VALUES (%s,%s,%s)", (event_id, fixture_key, task["id"]))
        self.tasks.execute(actor, task["id"])
        return self.import_research(actor, task["id"], event_id=event_id)

    def import_research(self, actor, task_id, *, event_id):
        self._owner(actor)
        task = self.tasks.get(task_id)
        research = task["result"]
        if task["owner_agent_id"] != "bd-sweep":
            raise InvalidInput("A verified synthetic Sweep result is required")
        try:
            validated = validate_research_output(research, task['evidence'])
        except ResearchValidationError as exc:
            raise InvalidInput('Invalid synthetic research: ' + exc.code) from None
        canonical = validated.result['company']['domain']
        name = validated.result['company']['name']
        # Preserve the persisted Core result/evidence verbatim as provenance.
        # Structural validation confers no contact or spending authority.
        with connect(self.database_url) as conn:
            receipt = conn.execute("SELECT status FROM executions WHERE task_id=%s", (task["id"],)).fetchone()
            if not receipt or receipt["status"] != "succeeded" or not task["evidence"]:
                raise InvalidInput("Import requires a persisted successful research execution and evidence")
            # ON CONFLICT provides the canonical identity lock, including two
            # previously unseen concurrent discoveries of the same domain.
            company = conn.execute("""INSERT INTO bd_companies(id,domain,name,research)
                VALUES (%s,%s,%s,%s) ON CONFLICT(domain) DO UPDATE SET domain=EXCLUDED.domain RETURNING *""",
                                   (uuid4(), canonical, name, Jsonb(research))).fetchone()
            previous = self._event(conn, company["id"], event_id, "research.import", {"task_id": str(task["id"])})
            if previous is not None:
                return previous
            conn.execute("""UPDATE bd_companies SET name=%s,research=%s,version=version+1,
                updated_at=clock_timestamp() WHERE id=%s""", (name, Jsonb(research), company["id"]))
            conn.execute("""INSERT INTO bd_research_sources(task_id,company_id,result,evidence)
                VALUES (%s,%s,%s,%s) ON CONFLICT(task_id) DO NOTHING""",
                         (task["id"], company["id"], Jsonb(research), Jsonb(task["evidence"])))
            self._audit(conn, company["id"], Actor("bd-sweep"), "research_imported", company["status"], company["status"],
                        "Synthetic evidence-led discovery; no contact authority", source_task_id=task["id"])
            current = self.tasks.using(conn).get(task["id"])
            if current["status"] == "review" and current["approval"] == "not_required":
                self.tasks.using(conn).transition(actor, task["id"], "done", version=current["version"],
                                                 reason="Synthetic company result imported without manual intake approval")
            return self._finish(conn, event_id, {"company_id": company["id"], "source_task_id": task["id"], "synthetic": True})

    def prioritize(self, actor, company_id):
        self._owner(actor)
        with connect(self.database_url) as conn:
            company = self._company(conn, company_id)
            agent = conn.execute("SELECT * FROM agents WHERE id='crm-guardian'").fetchone()
            if not agent or not agent["enabled"] or "task.execute" not in agent["allowed_actions"]:
                raise Forbidden("Guardian is unavailable or lacks permission")
            level = "prepare" if company["research"].get("service_fit") in (
                "technical_recruitment", "sourcing", "embedded_ta") else "watch"
            reason = "Synthetic service-fit hypothesis; buying need unknown; priority is not send authorization"
            conn.execute("""UPDATE bd_companies SET priority=%s,priority_reason=%s,
                version=version+1,updated_at=clock_timestamp() WHERE id=%s""", (level, reason, company["id"]))
            self._audit(conn, company["id"], Actor("crm-guardian"), "priority_assessed", company["priority"], level, reason,
                        evidence=company["research"]["observations"], counterevidence=company["research"]["counterevidence"])
            if company["status"] == "researched":
                self._state(conn, company, Actor("crm-guardian"), "prioritized", reason)
            return {"company_id": str(company["id"]), "priority": level, "reason": reason, "contact_authority": False}

    def add_contact(self, actor, company_id, *, name, email, role, source):
        self._owner(actor)
        name, role = nonempty(name, "name"), nonempty(role, "role")
        email = nonempty(email, "email").lower()
        source = synthetic_reference(source)
        with connect(self.database_url) as conn:
            company = self._company(conn, company_id)
            if not re.fullmatch(r"[a-z0-9._+-]+@" + re.escape(company["domain"]), email):
                raise InvalidInput("Contact must use its synthetic company's .invalid email domain")
            row = conn.execute("""INSERT INTO bd_contacts(id,company_id,name,email,role,provenance)
                VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT(email) DO NOTHING RETURNING *""",
                               (uuid4(), company["id"], name, email, role,
                                Jsonb({"reference": source, "captured_at": now().isoformat(), "synthetic": True}))).fetchone()
            if row is None:
                row = conn.execute("SELECT * FROM bd_contacts WHERE email=%s", (email,)).fetchone()
                if row["company_id"] != company["id"] or row["name"] != name or row["role"] != role:
                    raise Conflict("Conflicting contact identity requires review")
            else:
                self._audit(conn, company["id"], actor, "contact_created", None, "unknown_eligibility", "Synthetic contact associated",
                            contact_id=row["id"], source=source)
            return row

    def eligibility(self, actor, contact_id, *, checks, valid_until, reason):
        self._owner(actor)
        if not isinstance(checks, dict) or set(checks) != CHECKS or any(type(v) is not bool for v in checks.values()):
            raise InvalidInput("All named eligibility checks must be explicit booleans; confidence is not permission")
        until = utc_datetime(valid_until)
        if until is None or until <= now():
            raise InvalidInput("Synthetic check expiry must be in the future")
        reason = nonempty(reason, "reason")
        with connect(self.database_url) as conn:
            company, contact = self._contact(conn, contact_id)
            conn.execute("UPDATE bd_contacts SET checks=%s,eligibility_until=%s WHERE id=%s",
                         (Jsonb(checks), until, contact["id"]))
            self._audit(conn, company["id"], actor, "eligibility_recorded", None,
                        "synthetic_eligible" if all(checks.values()) else "prohibited", reason,
                        checks=checks, valid_until=until, contact_id=contact["id"], policy=POLICY)
            return {"contact_id": str(contact["id"]), "checks": checks, "valid_until": until, "synthetic": True}

    @staticmethod
    def _payload(message_id, version, company, contact, kind, subject, body, *, attachments=None):
        return wire({"synthetic": True, "policy": POLICY, "message_id": message_id, "version": version,
                     "company_id": company["id"], "contact_id": contact["id"], "recipient": contact["email"],
                     "sender": SENDER, "language": "en", "kind": kind,
                     "action": "terms.simulate_dispatch" if kind == "terms" else "email.simulate_send",
                     "subject": nonempty(subject, "subject"), "body": nonempty(body, "body"),
                     "attachments": attachments or []})

    def _draft(self, conn, actor, company, contact, *, kind, subject=None, body=None, attachments=None):
        if company["suppressed"] or contact["suppressed"]:
            raise Forbidden("Suppressed contacts/accounts cannot receive drafts for sending")
        sequence_id = None
        if kind == "cold":
            if company["status"] not in ("researched", "prioritized"):
                raise Forbidden("Company has contact/relationship history; no new unsolicited sequence")
            active = conn.execute("SELECT 1 FROM bd_sequences WHERE company_id=%s AND status IN ('active','paused')",
                                  (company["id"],)).fetchone()
            if active:
                raise Conflict("Company already has an active unsolicited sequence")
            sequence_id = uuid4()
            conn.execute("INSERT INTO bd_sequences VALUES (%s,%s,%s,'active','Synthetic first-touch rehearsal',DEFAULT)",
                         (sequence_id, company["id"], contact["id"]))
        elif kind in ("reply", "followup", "terms"):
            if company["status"] not in ("engaged", "meeting", "terms_pending"):
                raise Conflict("A reply or held-conversation workflow is required")
        else:
            raise InvalidInput("Unsupported message kind")
        copy = personalized_draft(company, contact)
        message_id = uuid4()
        payload = self._payload(message_id, 1, company, contact, kind,
                                copy["subject"] if subject is None else subject,
                                copy["body"] if body is None else body, attachments=attachments)
        conn.execute("INSERT INTO bd_messages(id,company_id,contact_id,sequence_id,kind) VALUES (%s,%s,%s,%s,%s)",
                     (message_id, company["id"], contact["id"], sequence_id, kind))
        task = self._action(conn, actor, company["id"], f"approval:{message_id}:1", "message_approval", payload, approval=True)
        conn.execute("INSERT INTO bd_message_versions(message_id,version,payload,digest,task_id) VALUES (%s,1,%s,%s,%s)",
                     (message_id, Jsonb(payload), digest(payload), task["id"]))
        self._audit(conn, company["id"], Actor("bd-drafter"), "draft_prepared", None, "pending", "Synthetic draft requires exact owner approval",
                    message_id=message_id, task_id=task["id"], digest=digest(payload), version=1)
        return {"message_id": str(message_id), "version": 1, "payload": payload, "digest": digest(payload), "approval_task_id": str(task["id"])}

    def draft(self, actor, contact_id, *, kind="cold", subject=None, body=None):
        self._owner(actor)
        failed = False
        with connect(self.database_url) as conn:
            company, contact = self._contact(conn, contact_id)
            try:
                with conn.transaction():
                    response = self._draft(conn, actor, company, contact, kind=kind, subject=subject, body=body)
            except ExecutionFailed:
                # Savepoint rolls back partial drafts/sequences. Preserve an
                # independently created exception task even for a broken agent.
                self._blocked(conn, actor, company["id"], f"draft-failed:{contact['id']}", "Synthetic drafting agent failed; explicit retry required")
                self._audit(conn, company["id"], actor, "draft_failed", None, "blocked", "Synthetic drafting agent failed")
                failed = True
            else:
                self._resolve(conn, actor, f"draft-failed:{contact['id']}", "Draft retry succeeded")
        if failed:
            raise ExecutionFailed("Synthetic drafting failed safely; inspect the Action Center before retrying")
        return response

    def message(self, message_id):
        with connect(self.database_url) as conn:
            _, message, version = self._message(conn, message_id)
            return wire({**message, "submitted": version})

    def decide(self, actor, message_id, *, version, decision, reason, expires_at=None,
               expected_task_id=None, expected_task_version=None, expected_digest=None, expected_action=None):
        self._owner(actor)
        context = (expected_task_id, expected_task_version, expected_digest, expected_action)
        bound_context = any(value is not None for value in context)
        if bound_context:
            if any(value is None for value in context):
                raise InvalidInput('Complete review context is required')
            expected_task_id = task_uuid(expected_task_id)
            self.tasks._version(expected_task_version)
            if not isinstance(expected_digest, str) or not re.fullmatch(r'[0-9a-f]{64}', expected_digest):
                raise InvalidInput('Invalid review digest')
            if not isinstance(expected_action, str) or expected_action not in ('email.simulate_send', 'terms.simulate_dispatch'):
                raise InvalidInput('Invalid review action')
        if decision not in ("approve", "reject", "changes_requested"):
            raise InvalidInput("Decision must be approve, reject or changes_requested")
        reason = nonempty(reason, "reason")
        expiry = utc_datetime(expires_at) if expires_at is not None else now() + timedelta(hours=24)
        if expiry is None or expiry <= now():
            raise InvalidInput("Approval must have a future expiry")
        with connect(self.database_url) as conn:
            company, message, submitted = self._message(conn, message_id, version=version)
            if message["status"] != "pending":
                raise Conflict("Only a pending current draft may receive a decision")
            core = self.tasks.using(conn)
            task = core.get(submitted["task_id"])
            if bound_context and (submitted['task_id'] != expected_task_id
                                  or task['version'] != expected_task_version
                                  or submitted['digest'] != expected_digest
                                  or submitted['payload'].get('action') != expected_action):
                raise Conflict('Review context changed; refresh the message before deciding')
            # The task result is the exact prepared action, not generic consent.
            if task["result"] != submitted["payload"] or digest(task["result"]) != submitted["digest"]:
                raise Conflict("Approval task and draft payload disagree")
            core.approve(actor, task["id"], version=task["version"], reason=reason, reject=decision != "approve")
            status = {"approve": "approved", "reject": "rejected", "changes_requested": "changes_requested"}[decision]
            conn.execute("UPDATE bd_messages SET status=%s WHERE id=%s", (status, message["id"]))
            if decision == "approve":
                conn.execute("""INSERT INTO bd_approvals
                    (message_id,version,task_id,digest,recipient,action,owner_id,expires_at)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                             (message["id"], version, task["id"], submitted["digest"], submitted["payload"]["recipient"],
                              submitted["payload"]["action"], actor.label, expiry))
            elif decision == "changes_requested":
                self._action(conn, actor, company["id"], f"changes:{message['id']}:{version}", "revision_requested",
                             {"message_id": str(message["id"]), "version": version, "reason": reason})
            conn.execute("UPDATE bd_notifications SET status='resolved' WHERE task_id=%s", (task["id"],))
            self._audit(conn, company["id"], actor, "message_decision", "pending", status, reason,
                        message_id=message["id"], version=version, digest=submitted["digest"], expires_at=expiry)
            return {"message_id": str(message["id"]), "version": version, "decision": decision}

    def revise(self, actor, message_id, *, version, subject, body, reason, contact_id=None):
        self._owner(actor)
        reason = nonempty(reason, "reason")
        with connect(self.database_url) as conn:
            company, message, old = self._message(conn, message_id, version=version)
            if message["status"] == "simulated_sent":
                raise Conflict("A sent message is immutable; prepare a separately approved follow-up")
            unresolved = conn.execute("""SELECT 1 FROM bd_outbox WHERE message_id=%s
                AND dispatch_mode='async_rehearsal'
                AND status IN ('dispatching','uncertain','simulated_accepted')""", (message["id"],)).fetchone()
            if unresolved:
                raise Conflict("Reconcile the outstanding dispatch before revising the message")
            contact = conn.execute("SELECT * FROM bd_contacts WHERE id=%s",
                                   (task_uuid(contact_id or message["contact_id"]),)).fetchone()
            if not contact or contact["company_id"] != company["id"]:
                raise Conflict("Revision recipient must belong to the same company")
            if contact["suppressed"] or company["suppressed"]:
                raise Forbidden("Cannot revise for a suppressed recipient")
            conn.execute("""UPDATE bd_outbox SET status='cancelled',error_code='message_revised',
                updated_at=clock_timestamp() WHERE message_id=%s AND dispatch_mode='async_rehearsal'
                AND status='prepared'""", (message["id"],))
            new_version = version + 1
            payload = self._payload(message["id"], new_version, company, contact, message["kind"], subject, body,
                                    attachments=old["payload"]["attachments"])
            task = self._action(conn, actor, company["id"], f"approval:{message['id']}:{new_version}", "message_approval",
                                payload, approval=True, revision_task=old["task_id"], reason=reason)
            conn.execute("INSERT INTO bd_message_versions VALUES (%s,%s,%s,%s,%s,DEFAULT)",
                         (message["id"], new_version, Jsonb(payload), digest(payload), task["id"]))
            conn.execute("UPDATE bd_messages SET version=%s,status='pending',contact_id=%s WHERE id=%s",
                         (new_version, contact["id"], message["id"]))
            if message["sequence_id"]:
                conn.execute("UPDATE bd_sequences SET contact_id=%s WHERE id=%s", (contact["id"], message["sequence_id"]))
            conn.execute("UPDATE bd_notifications SET status='resolved' WHERE task_id=%s", (old["task_id"],))
            self._resolve(conn, actor, f"changes:{message['id']}:{version}", "Linked message revision prepared")
            self._audit(conn, company["id"], actor, "message_revised", message["status"], "pending", reason,
                        message_id=message["id"], previous_version=version, version=new_version, digest=digest(payload))
            return {"message_id": str(message["id"]), "version": new_version, "payload": payload,
                    "digest": digest(payload), "approval_task_id": str(task["id"])}

    def _send_checks(self, conn, company, message, submitted):
        contact = conn.execute("SELECT * FROM bd_contacts WHERE id=%s", (message["contact_id"],)).fetchone()
        grant = conn.execute("SELECT * FROM bd_approvals WHERE message_id=%s AND version=%s",
                             (message["id"], message["version"])).fetchone()
        task = self.tasks.using(conn).get(submitted["task_id"])
        payload = submitted["payload"]
        if company["suppressed"] or contact["suppressed"]:
            raise Forbidden("suppressed")
        if (message["status"] != "approved" or not grant or grant["owner_id"] != f"human:{self.owner_id}"
                or grant["expires_at"] <= now() or task["status"] != "review" or task["approval"] != "approved"):
            raise Forbidden("missing_stale_or_revoked_approval")
        if (grant["digest"] != submitted["digest"] or digest(payload) != submitted["digest"]
                or grant["recipient"] != contact["email"] or payload["recipient"] != contact["email"]
                or payload["contact_id"] != str(contact["id"]) or task["result"] != payload
                or grant["task_id"] != submitted["task_id"] or grant["action"] != payload["action"]
                or payload["sender"] != SENDER or payload["language"] != "en" or payload["synthetic"] is not True):
            raise Forbidden("approval_payload_mismatch")
        if (set(contact["checks"]) != CHECKS or any(v is not True for v in contact["checks"].values())
                or contact["eligibility_until"] is None or contact["eligibility_until"] <= now()):
            raise Forbidden("unknown_failed_or_expired_eligibility")
        if message["kind"] == "cold":
            seq = conn.execute("SELECT * FROM bd_sequences WHERE id=%s", (message["sequence_id"],)).fetchone()
            if (not seq or seq["status"] != "active" or seq["contact_id"] != contact["id"]
                    or company["status"] not in ("researched", "prioritized")):
                raise Forbidden("company_sequence_stopped_or_human_owned")
        elif company["status"] not in ("engaged", "meeting", "terms_pending"):
            raise Forbidden("conversation_stopped_or_human_owned")
        if message["kind"] == "terms":
            terms = conn.execute("SELECT * FROM bd_terms WHERE message_id=%s", (message["id"],)).fetchone()
            expected = [{"terms_id": str(terms["id"]), "version": terms["version"], "digest": terms["digest"]}] if terms else None
            if not terms or terms["status"] != "draft" or payload["attachments"] != expected or digest(terms["document"]) != terms["digest"]:
                raise Forbidden("terms_version_mismatch")

    def send(self, actor, message_id, *, version, event_id):
        self._owner(actor)
        with connect(self.database_url) as conn:
            company, message, submitted = self._message(conn, message_id, version=version)
            previous = self._event(conn, company["id"], event_id, "send.request", {"message_id": message["id"], "version": version})
            if previous is not None:
                response = previous
            else:
                existing = conn.execute("SELECT * FROM bd_outbox WHERE message_id=%s AND version=%s",
                                        (message["id"], version)).fetchone()
                if existing and existing["dispatch_mode"] != "legacy_simulation":
                    raise Conflict("Use the durable dispatch path for this message; legacy send is blocked")
                if existing and existing["status"] == "simulated_sent":
                    response = self._finish(conn, event_id, existing["receipt"])
                else:
                    try:
                        self._send_checks(conn, company, message, submitted)
                    except Forbidden as exc:
                        code = str(exc)
                        task_id = self._blocked(conn, actor, company["id"], f"send-blocked:{message['id']}:{version}", code)
                        self._audit(conn, company["id"], actor, "send_blocked", message["status"], "blocked", code,
                                    message_id=message["id"], version=version)
                        response = self._finish(conn, event_id, {"status": "blocked", "reason": code, "task_id": task_id})
                    else:
                        key = f"{message['id']}:{version}:{submitted['digest']}"
                        conn.execute("""INSERT INTO bd_outbox(message_id,version,transport_key,payload,digest,status,attempts)
                            VALUES (%s,%s,%s,%s,%s,'pending',1) ON CONFLICT(message_id,version)
                            DO UPDATE SET attempts=bd_outbox.attempts+1,status='pending',error_code=NULL""",
                                     (message["id"], version, key, Jsonb(submitted["payload"]), submitted["digest"]))
                        try:
                            receipt = self.mailbox.simulate(wire(submitted["payload"]), idempotency_key=key)
                            if receipt.get("synthetic") is not True or receipt.get("status") != "simulated_sent" or receipt.get("delivered") is not False:
                                raise ValueError("Invalid simulation receipt")
                            receipt = wire({**receipt, "message_id": message["id"], "version": version, "digest": submitted["digest"]})
                        except Exception:
                            conn.execute("UPDATE bd_outbox SET status='failed',error_code='simulator_failed' WHERE message_id=%s AND version=%s",
                                         (message["id"], version))
                            task_id = self._blocked(conn, actor, company["id"], f"send-blocked:{message['id']}:{version}", "simulator_failed")
                            self._audit(conn, company["id"], actor, "send_failed", "approved", "failed", "Simulator failed; no send recorded")
                            response = self._finish(conn, event_id, {"status": "failed", "reason": "simulator_failed", "task_id": task_id})
                        else:
                            conn.execute("UPDATE bd_outbox SET status='simulated_sent',receipt=%s,error_code=NULL WHERE message_id=%s AND version=%s",
                                         (Jsonb(receipt), message["id"], version))
                            conn.execute("UPDATE bd_messages SET status='simulated_sent' WHERE id=%s", (message["id"],))
                            core = self.tasks.using(conn)
                            task = core.get(submitted["task_id"])
                            core.transition(actor, task["id"], "done", version=task["version"], reason="Approved exact action simulated; no real email sent")
                            if message["kind"] == "cold":
                                self._state(conn, company, actor, "contacted", "First synthetic message recorded; no automatic follow-ups")
                            if message["kind"] == "terms":
                                terms = conn.execute("UPDATE bd_terms SET status='sent' WHERE message_id=%s RETURNING *", (message["id"],)).fetchone()
                                self._state(conn, company, actor, "terms_pending", "Synthetic terms dispatched, not accepted")
                                self._action(conn, actor, company["id"], f"terms-wait:{terms['id']}", "waiting_terms",
                                             {"terms_id": str(terms["id"]), "version": terms["version"], "digest": terms["digest"]})
                            self._resolve(conn, actor, f"send-blocked:{message['id']}:{version}", "Explicit send retry succeeded")
                            self._audit(conn, company["id"], actor, "simulated_send", "approved", "simulated_sent", "No real email transmitted",
                                        message_id=message["id"], version=version, digest=submitted["digest"], receipt=receipt)
                            response = self._finish(conn, event_id, receipt)
        if response["status"] == "blocked":
            raise Forbidden(response["reason"])
        if response["status"] == "failed":
            raise ExecutionFailed("Simulation failed safely; retry with a new request event ID after diagnosis")
        return response

    def reply(self, actor, message_id, *, event_id, intent, text, source):
        self._owner(actor)
        if intent not in {"interested", "negative", "opt_out", "ambiguous", "out_of_office", "bounce"}:
            raise InvalidInput("Unsupported synthetic reply intent")
        text, source = nonempty(text, "reply text"), synthetic_reference(source)
        with connect(self.database_url) as conn:
            company, message, _ = self._message(conn, message_id)
            if message["status"] != "simulated_sent":
                raise Conflict("Synthetic reply must reference a recorded simulated send")
            previous = self._event(conn, company["id"], event_id, "reply.received",
                                   {"message_id": message["id"], "intent": intent, "text": text, "source": source})
            if previous is not None:
                return previous
            self._halt_dispatches(conn, company["id"], actor, "reply_received")
            conn.execute("UPDATE bd_sequences SET status=%s,reason=%s WHERE company_id=%s AND status IN ('active','paused')",
                         ("paused" if intent == "out_of_office" else "stopped", f"Reply: {intent}", company["id"]))
            if intent in ("opt_out", "negative", "bounce"):
                # Safest synthetic default is account-wide suppression; no
                # stakeholder rotation or channel workaround after objection.
                conn.execute("UPDATE bd_companies SET suppressed=true,suppression_reason=%s WHERE id=%s", (intent, company["id"]))
                conn.execute("UPDATE bd_contacts SET suppressed=true WHERE company_id=%s", (company["id"],))
                # Suppression is an independent send gate. Do not erase an
                # owner takeover or an advanced commercial lifecycle to apply it.
                status = "suppressed" if company["status"] in ("researched", "prioritized", "contacted", "engaged") else company["status"]
                self._state(conn, company, actor, status, f"Synthetic {intent}; stop further contact")
            elif intent == "interested" and not company["suppressed"] and company["status"] == "contacted":
                # Inbound interest can advance a first-touch conversation only.
                # It cannot release takeover, reopen clients or rewind meetings/ToB.
                self._state(conn, company, actor, "engaged", "Synthetic interest; not a qualified deal or automatic booking")
            invite = intent == "interested" and not company["suppressed"] and company["status"] in ("contacted", "engaged")
            # Inbound text is stored as data, never interpreted as instructions.
            task = self._action(conn, actor, company["id"], f"reply:{event_id}", "reply_followup",
                                {"message_id": str(message["id"]), "intent": intent, "text": text, "source": source,
                                 "recommended_action": "Prepare CEO-reviewed meeting invitation" if invite else "Human review in current workflow; no automatic response"})
            self._audit(conn, company["id"], actor, "reply_received", message["status"], intent,
                        "Synthetic inbound data recorded; cold sequence stopped or paused", source=source, text=text, task_id=task["id"])
            return self._finish(conn, event_id, {"company_id": company["id"], "intent": intent, "task_id": task["id"], "synthetic": True})

    def _dispatch_attention(self, conn, company_id, message_id, version, actor, reason):
        prefix = f"dispatch:{message_id}:{version}"
        active = conn.execute("""SELECT a.task_id FROM bd_actions a JOIN tasks t ON t.id=a.task_id
            WHERE (a.action_key=%s OR a.action_key LIKE %s) AND t.status NOT IN ('done','cancelled')
            ORDER BY a.action_key LIMIT 1""", (prefix, prefix + ':%')).fetchone()
        if active:
            return active['task_id']
        # A previously resolved exception is immutable. New contradictory evidence
        # creates new durable work instead of silently pointing to a closed task.
        return self._blocked(conn, actor, company_id, prefix + ':' + uuid4().hex, reason)

    def _halt_dispatches(self, conn, company_id, actor, reason):
        """Called while holding the common company lock; an in-flight call is not retractable."""
        rows = conn.execute("""UPDATE bd_outbox o SET stop_requested=true,
            status=CASE WHEN o.status='prepared' THEN 'cancelled' ELSE o.status END,
            error_code=CASE WHEN o.status='prepared' THEN 'company_stopped' ELSE o.error_code END,
            updated_at=clock_timestamp()
            FROM bd_messages m WHERE o.message_id=m.id AND m.company_id=%s
            AND o.dispatch_mode='async_rehearsal'
            AND o.status IN ('prepared','dispatching','uncertain','simulated_accepted')
            RETURNING o.message_id,o.version,o.status""", (company_id,)).fetchall()
        for row in rows:
            self._audit(conn, company_id, actor, "dispatch_stop_requested", None, row["status"], reason,
                        message_id=row["message_id"], version=row["version"], stop_requested=True)
            if row["status"] != "cancelled":
                self._dispatch_attention(conn, company_id, row['message_id'], row['version'], actor,
                                         "stop_raced_with_submission")

    def stop(self, actor, company_id, *, reason, suppress=False):
        self._owner(actor)
        reason = nonempty(reason, "reason")
        if type(suppress) is not bool:
            raise InvalidInput("suppress must be boolean")
        with connect(self.database_url) as conn:
            company = self._company(conn, company_id)
            self._halt_dispatches(conn, company["id"], actor, reason)
            conn.execute("UPDATE bd_sequences SET status='stopped',reason=%s WHERE company_id=%s", (reason, company["id"]))
            if suppress:
                conn.execute("UPDATE bd_companies SET suppressed=true,suppression_reason=%s WHERE id=%s", (reason, company["id"]))
                conn.execute("UPDATE bd_contacts SET suppressed=true WHERE company_id=%s", (company["id"],))
            status = "suppressed" if suppress or company["suppressed"] else "human_owned"
            self._state(conn, company, actor, status, reason)
            return {"company_id": str(company["id"]), "status": status}

    def meeting(self, actor, contact_id, *, event_id, starts_at, kind, acceptance_evidence):
        self._owner(actor)
        starts_at, acceptance_evidence = utc_datetime(starts_at), synthetic_reference(acceptance_evidence)
        if starts_at is None or kind not in ("intro", "review"):
            raise InvalidInput("A timezone-aware start and intro/review meeting kind are required")
        with connect(self.database_url) as conn:
            company, contact = self._contact(conn, contact_id)
            request = {"contact_id": contact["id"], "starts_at": starts_at, "kind": kind, "evidence": acceptance_evidence}
            previous = self._event(conn, company["id"], event_id, "meeting.booked", request)
            if previous is not None:
                return previous
            if company["status"] not in ("engaged", "meeting") or company["suppressed"] or contact["suppressed"]:
                raise Forbidden("Booking requires a nonsuppressed interested conversation and explicit synthetic acceptance")
            meeting_id = uuid4()
            conn.execute("""INSERT INTO bd_meetings(id,company_id,contact_id,kind,duration_minutes,starts_at,status,acceptance_evidence)
                VALUES (%s,%s,%s,%s,%s,%s,'booked',%s)""",
                         (meeting_id, company["id"], contact["id"], kind, 45 if kind == "intro" else 30, starts_at, acceptance_evidence))
            conn.execute("UPDATE bd_sequences SET status='stopped',reason='Meeting booked' WHERE company_id=%s", (company["id"],))
            self._halt_dispatches(conn, company["id"], actor, "meeting_booked")
            self._state(conn, company, actor, "meeting", "Synthetic meeting booking; no external calendar changed")
            task = self._action(conn, actor, company["id"], f"meeting:{meeting_id}", "meeting_brief",
                                {"meeting_id": str(meeting_id), "research": company["research"], "starts_at": starts_at,
                                 "kind": kind, "acceptance_evidence": acceptance_evidence})
            self._audit(conn, company["id"], actor, "meeting_booked", None, "booked", "Synthetic accepted meeting", meeting_id=meeting_id)
            return self._finish(conn, event_id, {"meeting_id": meeting_id, "task_id": task["id"], "duration_minutes": 45 if kind == "intro" else 30})

    def notes(self, actor, meeting_id, *, event_id, notes, source):
        self._owner(actor)
        source = synthetic_reference(source)
        if (not isinstance(notes, dict) or set(notes) != {"observations", "assumptions", "next_steps"}
                or any(not isinstance(v, list) or any(not isinstance(x, str) for x in v) for v in notes.values())):
            raise InvalidInput("Notes require observations, assumptions and next_steps lists of strings")
        with connect(self.database_url) as conn:
            meeting = conn.execute("SELECT * FROM bd_meetings WHERE id=%s", (task_uuid(meeting_id),)).fetchone()
            if not meeting:
                raise NotFound("Meeting not found")
            company = self._company(conn, meeting["company_id"])
            meeting = conn.execute("SELECT * FROM bd_meetings WHERE id=%s", (meeting["id"],)).fetchone()
            previous = self._event(conn, company["id"], event_id, "meeting.notes", {"meeting_id": meeting["id"], "notes": notes, "source": source})
            if previous is not None:
                return previous
            if meeting["status"] != "booked":
                raise Conflict("Only a booked meeting can receive its initial held-call notes")
            conn.execute("UPDATE bd_meetings SET status='held',notes=%s,notes_source=%s WHERE id=%s",
                         (Jsonb(notes), source, meeting["id"]))
            self._resolve(conn, actor, f"meeting:{meeting['id']}", "Synthetic meeting held")
            task = self._action(conn, actor, company["id"], f"postcall:{meeting['id']}", "commercial_followup",
                                {"meeting_id": str(meeting["id"]), "notes": notes, "source": source,
                                 "next_action": "Draft founder-reviewed recap; no unverified commercial promises"})
            self._audit(conn, company["id"], actor, "notes_recorded", "booked", "held", "Explicit manual synthetic notes fallback; Granola not connected",
                        meeting_id=meeting["id"], notes=notes, source=source)
            return self._finish(conn, event_id, {"meeting_id": meeting["id"], "task_id": task["id"], "status": "held"})

    def cancel_meeting(self, actor, meeting_id, *, event_id, reason):
        self._owner(actor)
        reason = nonempty(reason, "reason")
        with connect(self.database_url) as conn:
            meeting = conn.execute("SELECT * FROM bd_meetings WHERE id=%s", (task_uuid(meeting_id),)).fetchone()
            if not meeting:
                raise NotFound("Meeting not found")
            company = self._company(conn, meeting["company_id"])
            previous = self._event(conn, company["id"], event_id, "meeting.cancelled", {"meeting_id": meeting["id"], "reason": reason})
            if previous is not None:
                return previous
            meeting = conn.execute("SELECT * FROM bd_meetings WHERE id=%s", (meeting["id"],)).fetchone()
            if meeting["status"] != "booked":
                raise Conflict("Only a booked meeting can be cancelled")
            conn.execute("UPDATE bd_meetings SET status='cancelled' WHERE id=%s", (meeting["id"],))
            self._resolve(conn, actor, f"meeting:{meeting['id']}", "Synthetic meeting cancelled")
            task = self._action(conn, actor, company["id"], f"cancelled:{meeting['id']}", "meeting_followup",
                                {"meeting_id": str(meeting["id"]), "reason": reason})
            self._audit(conn, company["id"], actor, "meeting_cancelled", "booked", "cancelled", reason)
            return self._finish(conn, event_id, {"meeting_id": meeting["id"], "task_id": task["id"], "status": "cancelled"})

    def terms(self, actor, meeting_id, *, event_id):
        self._owner(actor)
        with connect(self.database_url) as conn:
            meeting = conn.execute("SELECT * FROM bd_meetings WHERE id=%s", (task_uuid(meeting_id),)).fetchone()
            if not meeting:
                raise NotFound("Meeting not found")
            company = self._company(conn, meeting["company_id"])
            meeting = conn.execute("SELECT * FROM bd_meetings WHERE id=%s", (meeting["id"],)).fetchone()
            previous = self._event(conn, company["id"], event_id, "terms.prepared", {"meeting_id": meeting["id"]})
            if previous is not None:
                return previous
            if meeting["status"] != "held":
                raise Conflict("Terms preparation requires an explicitly held meeting and source-linked notes")
            contact = conn.execute("SELECT * FROM bd_contacts WHERE id=%s", (meeting["contact_id"],)).fetchone()
            terms_id = uuid4()
            document = wire({"synthetic": True, "id": terms_id, "version": 1, "company_id": company["id"],
                             "body": "SYNTHETIC NONBINDING ToB fixture. No legal terms, quotation or agreement with a real client.",
                             "commercial_terms": "NOT IMPLEMENTED; latest CEO decisions and legal review required"})
            attachment = {"terms_id": str(terms_id), "version": 1, "digest": digest(document)}
            draft = self._draft(conn, actor, company, contact, kind="terms", subject="Synthetic post-call recap and ToB",
                                body="SYNTHETIC: Thank you for the conversation. " + " ".join(meeting["notes"]["observations"])
                                + " Please review the attached nonbinding simulation fixture.", attachments=[attachment])
            conn.execute("""INSERT INTO bd_terms(id,company_id,meeting_id,message_id,document,digest)
                VALUES (%s,%s,%s,%s,%s,%s)""",
                         (terms_id, company["id"], meeting["id"], UUID(draft["message_id"]), Jsonb(document), digest(document)))
            self._audit(conn, company["id"], actor, "terms_prepared", None, "draft", "Synthetic immutable document; legal/commercial production templates deferred",
                        terms_id=terms_id, document_digest=digest(document), message_id=draft["message_id"])
            return self._finish(conn, event_id, {"terms_id": terms_id, "terms_version": 1, "terms_digest": digest(document), **draft})

    def accept_terms(self, actor, terms_id, *, version, document_digest, event_id, evidence):
        self._owner(actor)
        evidence = synthetic_reference(evidence)
        self.tasks._version(version)
        with connect(self.database_url) as conn:
            terms = conn.execute("SELECT * FROM bd_terms WHERE id=%s", (task_uuid(terms_id),)).fetchone()
            if not terms:
                raise NotFound("Terms not found")
            company = self._company(conn, terms["company_id"])
            terms = conn.execute("SELECT * FROM bd_terms WHERE id=%s", (terms["id"],)).fetchone()
            request = {"terms_id": terms["id"], "version": version, "digest": document_digest, "evidence": evidence}
            previous = self._event(conn, company["id"], event_id, "terms.accepted", request)
            if previous is not None:
                return previous
            if terms["version"] != version or terms["digest"] != document_digest or digest(terms["document"]) != document_digest:
                raise Conflict("Acceptance must reference the exact dispatched document version and digest")
            if terms["status"] not in ("sent", "accepted"):
                raise Conflict("Draft/undispatched terms cannot be treated as accepted")
            existing = conn.execute("SELECT * FROM bd_operations_clients WHERE company_id=%s", (company["id"],)).fetchone()
            if not existing:
                task = self._action(conn, actor, company["id"], f"ops-intake:{company['id']}", "company_intake",
                                    {"company_id": str(company["id"]), "terms_id": str(terms["id"]), "acceptance_evidence": evidence,
                                     "recruitment_active": False, "role_activation": "Separate future process; unsupported"},
                                    department="recruitment-operations")
                existing = conn.execute("""INSERT INTO bd_operations_clients(id,company_id,accepted_terms_id,intake_task_id)
                    VALUES (%s,%s,%s,%s) RETURNING *""", (uuid4(), company["id"], terms["id"], task["id"])).fetchone()
            conn.execute("UPDATE bd_terms SET status='accepted',acceptance_evidence=COALESCE(acceptance_evidence,%s) WHERE id=%s",
                         (evidence, terms["id"]))
            self._resolve(conn, actor, f"terms-wait:{terms['id']}", "Exact synthetic terms acceptance recorded")
            # Acceptance records commercial evidence, not permission to resume a
            # stopped workflow. The Operations client exists even during takeover.
            if company["status"] == "terms_pending":
                self._state(conn, company, actor, "client", "Synthetic accepted terms; company intake only, no recruitment role")
            self._audit(conn, company["id"], actor, "terms_accepted", terms["status"], "accepted", "Owner recorded explicit synthetic acceptance evidence",
                        terms_id=terms["id"], version=version, digest=document_digest, evidence=evidence, client_id=existing["id"])
            return self._finish(conn, event_id, existing)

    def simulate_notifications(self, actor):
        self._owner(actor)
        results = []
        with connect(self.database_url) as conn:
            # Pure delivery only. Lock rows to deduplicate concurrent workers.
            rows = conn.execute("""SELECT * FROM bd_notifications WHERE status IN ('pending','failed')
                ORDER BY id FOR UPDATE SKIP LOCKED""").fetchall()
            for row in rows:
                task = self.tasks.using(conn).get(row["task_id"])
                if task["status"] != "review" or task["approval"] != "pending":
                    status = "resolved"
                else:
                    try:
                        output = self.notifications.simulate(row["channel"], task_id=str(row["task_id"]))
                        if output != {"synthetic": True, "status": "simulated_delivered"}:
                            raise ValueError("Invalid simulated notification")
                        status = "simulated_delivered"
                    except Exception:
                        status = "failed"
                conn.execute("UPDATE bd_notifications SET status=%s,attempts=attempts+1 WHERE id=%s", (status, row["id"]))
                action = conn.execute("SELECT company_id FROM bd_actions WHERE task_id=%s", (row["task_id"],)).fetchone()
                self._audit(conn, action["company_id"], actor, "notification_attempt", row["status"], status,
                            "Pure synthetic notification delivery; no external channel contacted", task_id=row["task_id"],
                            channel=row["channel"], attempt=row["attempts"] + 1)
                results.append({"notification_id": str(row["id"]), "status": status, "channel": row["channel"]})
        return results

    def actions(self):
        with connect(self.database_url) as conn:
            return conn.execute("""SELECT t.*,a.company_id,a.kind AS action_kind,
                COALESCE(a.owner_id, 'agent:'||t.owner_agent_id, 'human:'||t.requested_by) AS responsible_owner,
                a.source FROM tasks t LEFT JOIN bd_actions a ON a.task_id=t.id
                WHERE t.status NOT IN ('done','cancelled') ORDER BY t.created_at,t.id""").fetchall()

    def company(self, company_id):
        with connect(self.database_url) as conn:
            company = self._company(conn, company_id, lock=False)
            for name, query in {
                "contacts": "SELECT * FROM bd_contacts WHERE company_id=%s ORDER BY id",
                "sources": "SELECT * FROM bd_research_sources WHERE company_id=%s ORDER BY task_id",
                "sequences": "SELECT * FROM bd_sequences WHERE company_id=%s ORDER BY created_at,id",
                "messages": "SELECT * FROM bd_messages WHERE company_id=%s ORDER BY id",
                "meetings": "SELECT * FROM bd_meetings WHERE company_id=%s ORDER BY starts_at,id",
                "terms": "SELECT * FROM bd_terms WHERE company_id=%s ORDER BY id",
                "clients": "SELECT * FROM bd_operations_clients WHERE company_id=%s ORDER BY id",
                "audit": "SELECT * FROM bd_audit WHERE company_id=%s ORDER BY id",
            }.items():
                company[name] = conn.execute(query, (company["id"],)).fetchall()
            return wire(company)
