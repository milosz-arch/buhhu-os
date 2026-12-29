"""The only module permitted to mutate task, registry and audit data.

Every mutation locks the task and commits its audit events in the same
transaction. The CLI is a trusted local owner client, not a network API.
"""

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from uuid import UUID, uuid4

from psycopg import sql
from psycopg.types.json import Jsonb

from .adapters import AdapterOutput, default_adapters
from .db import connect


TRANSITIONS = {
    "inbox": {"assigned", "cancelled"},
    "assigned": {"in_progress", "blocked", "cancelled"},
    "in_progress": {"review", "blocked", "waiting", "cancelled"},
    "blocked": {"assigned", "in_progress", "cancelled"},
    "waiting": {"in_progress", "cancelled"},
    "review": {"done", "cancelled"},
    "done": set(),
    "cancelled": set(),
}
AGENT_ACTIONS = {"task.execute", "task.submit_result"}


class CoreError(Exception):
    pass


class InvalidInput(CoreError):
    pass


class Forbidden(CoreError):
    pass


class Conflict(CoreError):
    pass


class NotFound(CoreError):
    pass


class ExecutionFailed(CoreError):
    pass


@dataclass(frozen=True)
class Actor:
    id: str
    kind: str = "agent"

    @property
    def label(self):
        return f"{self.kind}:{self.id}"


def nonempty(value, field):
    if not isinstance(value, str) or not value.strip():
        raise InvalidInput(f"{field} must be a nonempty string")
    return value.strip()


def task_uuid(value):
    try:
        return UUID(str(value))
    except (ValueError, TypeError, AttributeError):
        raise InvalidInput("task ID must be a UUID") from None


def utc_datetime(value):
    if value is None:
        return None
    try:
        dt = datetime.fromisoformat(value) if isinstance(value, str) else value
        if not isinstance(dt, datetime) or dt.tzinfo is None or dt.utcoffset() is None:
            raise ValueError
        return dt.astimezone(timezone.utc)
    except (ValueError, TypeError):
        raise InvalidInput("due_at must be an ISO 8601 timestamp with a timezone") from None


class TaskService:
    def __init__(self, database_url, owner_id="buhhu", adapters=None, *, connection=None):
        self.database_url = database_url
        self._connection = connection
        self.owner_id = nonempty(owner_id, "owner_id")
        self.adapters = default_adapters() if adapters is None else adapters

    def using(self, connection):
        """Use a caller-owned transaction; this service still owns all task writes.

        Internal application composition only, never an agent/network endpoint.
        The caller commits/rolls back task and domain changes together.
        """
        return TaskService(self.database_url, self.owner_id, self.adapters, connection=connection)

    @contextmanager
    def _connect(self):
        if self._connection is not None:
            yield self._connection
        else:
            with connect(self.database_url) as conn:
                yield conn

    def _owner(self, actor):
        if not isinstance(actor, Actor) or actor.kind != "human" or actor.id != self.owner_id:
            raise Forbidden("Only the configured human owner may perform this operation")

    @staticmethod
    def _version(version):
        if type(version) is not int or version < 1:
            raise InvalidInput("version must be a positive integer")

    def _task(self, conn, task_id, *, lock=False, version=None):
        row = conn.execute(
            "SELECT * FROM tasks WHERE id = %s" + (" FOR UPDATE" if lock else ""),
            (task_uuid(task_id),),
        ).fetchone()
        if row is None:
            raise NotFound("Task not found")
        if version is not None:
            self._version(version)
            if row["version"] != version:
                raise Conflict("Stale task version; retrieve the task before retrying")
        row["dependencies"] = [r["dependency_id"] for r in conn.execute(
            "SELECT dependency_id FROM task_dependencies WHERE task_id = %s ORDER BY dependency_id",
            (row["id"],),
        )]
        return row

    def _event(self, conn, actor, kind, previous, next_state, reason, *, task=None,
               agent_id=None, details=None):
        conn.execute("""INSERT INTO audit_events
            (task_id, agent_id, actor, kind, previous_state, next_state, reason, task_version, details)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
            (task["id"] if task else None, agent_id, actor.label, kind, previous, next_state,
             nonempty(reason, "reason"), task["version"] if task else None, Jsonb(details or {})))

    def _change(self, conn, task, actor, kind, reason, *, event_details=None, **changes):
        # Field names are service constants, never adapter or CLI data.
        statement = sql.SQL("UPDATE tasks SET {}, version = version + 1, "
                            "updated_at = clock_timestamp() WHERE id = %s RETURNING *").format(
            sql.SQL(", ").join(sql.SQL("{} = %s").format(sql.Identifier(key)) for key in changes)
        )
        updated = conn.execute(statement, (*changes.values(), task["id"])).fetchone()
        self._event(conn, actor, kind, task["status"], updated["status"], reason, task=updated,
                    agent_id=updated["owner_agent_id"],
                    details={"changed_fields": list(changes), **(event_details or {})})
        updated["dependencies"] = task["dependencies"]
        return updated

    def _dependencies_done(self, conn, task):
        unfinished = conn.execute("""SELECT 1 FROM task_dependencies d
            JOIN tasks t ON t.id = d.dependency_id
            WHERE d.task_id = %s AND t.status <> 'done' LIMIT 1""", (task["id"],)).fetchone()
        if unfinished:
            raise Conflict("Task has unresolved dependencies")

    def register_agent(self, actor, data):
        self._owner(actor)
        required = {"id", "name", "department_id", "version", "capabilities", "enabled",
                    "allowed_actions", "adapter"}
        if not isinstance(data, dict) or set(data) != required:
            raise InvalidInput("Agent must contain exactly the registry contract fields")
        data = dict(data)
        for key in ("id", "name", "department_id", "version", "adapter"):
            data[key] = nonempty(data[key], key)
        for key in ("capabilities", "allowed_actions"):
            if not isinstance(data[key], list):
                raise InvalidInput(f"{key} must be a list of strings")
            data[key] = [nonempty(item, key) for item in data[key]]
        if type(data["enabled"]) is not bool:
            raise InvalidInput("enabled must be boolean")
        if not set(data["allowed_actions"]) <= AGENT_ACTIONS:
            raise Forbidden("v0.1 supports only task.execute and task.submit_result permissions")
        if data["adapter"] not in self.adapters:
            raise InvalidInput("Unknown adapter")
        with self._connect() as conn:
            inserted = conn.execute("""INSERT INTO agents
                (id, name, department_id, version, capabilities, enabled, allowed_actions, adapter)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (id) DO NOTHING RETURNING id""",
                (data["id"], data["name"], data["department_id"], data["version"],
                 Jsonb(data["capabilities"]), data["enabled"], Jsonb(data["allowed_actions"]),
                 data["adapter"])).fetchone()
            if not inserted:
                previous = conn.execute("SELECT * FROM agents WHERE id = %s", (data["id"],)).fetchone()
                if previous != data:
                    raise Conflict("Agent ID already registered with different settings")
            else:
                self._event(conn, actor, "agent_registered", None,
                            "enabled" if data["enabled"] else "disabled",
                            "Register agent with explicit permissions", agent_id=data["id"])
        return data

    def seed(self, actor):
        return self.register_agent(actor, {
            "id": "mock-sweep", "name": "Mock Sweep (SYNTHETIC)",
            "department_id": "business-development", "version": "0.1.0",
            "capabilities": ["synthetic_company_research"], "enabled": True,
            "allowed_actions": ["task.execute", "task.submit_result"], "adapter": "mock_sweep",
        })

    def agents(self):
        with self._connect() as conn:
            return conn.execute("SELECT * FROM agents ORDER BY id").fetchall()

    def create(self, actor, *, title, description="", department_id="business-development",
               priority="normal", due_at=None, dependencies=None, approval_required=True):
        self._owner(actor)
        title = nonempty(title, "title")
        department_id = nonempty(department_id, "department_id")
        if not isinstance(description, str):
            raise InvalidInput("description must be a string")
        if priority not in ("low", "normal", "high", "urgent"):
            raise InvalidInput("Invalid priority")
        if type(approval_required) is not bool:
            raise InvalidInput("approval_required must be boolean")
        if dependencies is not None and not isinstance(dependencies, (list, tuple)):
            raise InvalidInput("dependencies must be a list of task IDs")
        deps = [task_uuid(dep) for dep in (dependencies or [])]
        if len(deps) != len(set(deps)):
            raise InvalidInput("Duplicate dependency IDs")
        due_at = utc_datetime(due_at)
        with self._connect() as conn:
            return self._create_task(conn, actor, title=title, description=description,
                                     department_id=department_id, priority=priority, due_at=due_at,
                                     deps=deps, approval_required=approval_required)

    def _create_task(self, conn, actor, *, title, description, department_id, priority, due_at,
                     deps, approval_required=True, revision_of=None, revision_reason=None):
        for dep in deps:
            self._task(conn, dep)
        task = conn.execute("""INSERT INTO tasks
            (id, title, description, department_id, priority, due_at, requested_by, status,
             approval, revision_of, revision_reason)
            VALUES (%s, %s, %s, %s, %s, %s, %s, 'inbox', %s, %s, %s) RETURNING *""",
            (uuid4(), title, description, department_id, priority, due_at, actor.id,
             "pending" if approval_required else "not_required", revision_of, revision_reason)).fetchone()
        for dep in deps:
            conn.execute("INSERT INTO task_dependencies VALUES (%s, %s)", (task["id"], dep))
        self._event(conn, actor, "task_created", None, "inbox",
                    revision_reason if revision_of else "Owner requested task", task=task,
                    details={"revision_of": str(revision_of)} if revision_of else None)
        task["dependencies"] = sorted(deps)
        return task

    def revise(self, actor, task_id, *, version, reason, description=None):
        """Request changes atomically, preserving the old result and receipt.

        A revision link is distinct from dependencies: its cancelled predecessor
        must never prevent the new task from executing. Revisions always need a
        fresh owner approval, even if the original task had an exemption.
        """
        self._owner(actor)
        self._version(version)
        reason = nonempty(reason, "reason")
        if description is not None and not isinstance(description, str):
            raise InvalidInput("description must be a string")
        with self._connect() as conn:
            original = self._task(conn, task_id, lock=True, version=version)
            receipt = conn.execute("SELECT status FROM executions WHERE task_id=%s",
                                   (original["id"],)).fetchone()
            # Active states with a saved result can exist in pre-policy data.
            # They may be revised, but can never resubmit the old result.
            if (original["status"] not in {"review", "assigned", "in_progress", "blocked", "waiting"}
                    or original["result"] is None or not receipt or receipt["status"] != "succeeded"):
                raise Conflict("Revisions require a successful submitted result on a nonterminal task")
            revision = self._create_task(
                conn, actor, title=original["title"],
                description=original["description"] if description is None else description,
                department_id=original["department_id"], priority=original["priority"],
                due_at=original["due_at"], deps=original["dependencies"],
                revision_of=original["id"], revision_reason=reason,
            )
            original = self._change(
                conn, original, actor, "task_revised", reason,
                event_details={"revision_task_id": str(revision["id"])},
                status="cancelled", approval="rejected",
            )
            return {"original": original, "revision": revision}

    def get(self, task_id):
        with self._connect() as conn:
            return self._task(conn, task_id)

    def history(self, task_id):
        with self._connect() as conn:
            task = self._task(conn, task_id)
            return conn.execute("SELECT * FROM audit_events WHERE task_id = %s ORDER BY id",
                                (task["id"],)).fetchall()

    def assign(self, actor, task_id, agent_id, *, version, reason):
        self._owner(actor)
        self._version(version)
        with self._connect() as conn:
            task = self._task(conn, task_id, lock=True, version=version)
            if "assigned" not in TRANSITIONS[task["status"]]:
                raise Conflict("Assignment requires an inbox or blocked task")
            agent = conn.execute("SELECT * FROM agents WHERE id = %s", (agent_id,)).fetchone()
            self._check_agent(agent, task)
            return self._change(conn, task, actor, "task_assigned", reason,
                                owner_agent_id=agent_id, status="assigned")

    def _check_agent(self, agent, task):
        if agent is None or not agent["enabled"]:
            raise Forbidden("Agent is missing or disabled")
        if agent["department_id"] != task["department_id"]:
            raise Forbidden("Agent belongs to a different department")
        if not AGENT_ACTIONS <= set(agent["allowed_actions"]):
            raise Forbidden("Agent lacks execution or result submission permission")
        if agent["adapter"] not in self.adapters:
            raise InvalidInput("Registered adapter is unavailable")

    def transition(self, actor, task_id, target, *, version, reason):
        self._owner(actor)
        self._version(version)
        with self._connect() as conn:
            task = self._task(conn, task_id, lock=True, version=version)
            if task["status"] == "review" and target == "in_progress":
                raise Conflict("Use revise to request changes in a new linked task")
            if target not in TRANSITIONS[task["status"]]:
                raise Conflict(f"Transition {task['status']} -> {target} is forbidden")
            if target == "review":
                raise Conflict("Only a fresh successful execution can submit for review")
            if target in ("assigned", "in_progress") and task["owner_agent_id"] is None:
                raise Conflict("Assign a registered agent first")
            if target in ("in_progress", "done"):
                self._dependencies_done(conn, task)
            if target == "done" and task["approval"] not in ("approved", "not_required"):
                raise Forbidden("Human approval is required before completion")
            if target in ("review", "done") and task["result"] is None:
                raise Conflict("A persisted execution result is required for review/completion")
            return self._change(conn, task, actor, "status_changed", reason, status=target)

    def approve(self, actor, task_id, *, version, reason, reject=False):
        self._owner(actor)
        self._version(version)
        if type(reject) is not bool:
            raise InvalidInput("reject must be boolean")
        with self._connect() as conn:
            task = self._task(conn, task_id, lock=True, version=version)
            if task["status"] != "review" or task["approval"] != "pending":
                raise Conflict("Only a task awaiting approval in review can be approved/rejected")
            return self._change(conn, task, actor, "approval_rejected" if reject else "approval_granted",
                                reason, approval="rejected" if reject else "approved")

    def execute(self, actor, task_id):
        """Serialize calls, atomically save result + receipt + audit, replay success.

        Adapter failures commit a blocked state and a sanitized failure receipt.
        Process death/DB failure rolls back the entire attempt. Pure adapters
        have no external effects to duplicate if an interrupted attempt retries.
        """
        failure = None
        if not isinstance(actor, Actor):
            raise Forbidden("An authenticated local actor is required")
        with self._connect() as conn:
            task = self._task(conn, task_id, lock=True)
            agent = conn.execute("SELECT * FROM agents WHERE id = %s", (task["owner_agent_id"],)).fetchone()
            if actor.kind == "human":
                self._owner(actor)
            elif actor.kind != "agent" or actor.id != task["owner_agent_id"]:
                raise Forbidden("Only the owner or assigned agent may execute")
            self._check_agent(agent, task)
            receipt = conn.execute("SELECT * FROM executions WHERE task_id = %s", (task["id"],)).fetchone()
            if receipt and receipt["status"] == "succeeded":
                return {"task_id": task["id"], "replayed": True,
                        "result": receipt["result"], "evidence": receipt["evidence"]}
            if task["status"] not in ("assigned", "in_progress"):
                raise Conflict("Execution requires an assigned/in_progress task; explicitly reassign blocked tasks")
            self._dependencies_done(conn, task)
            execution_actor = Actor(agent["id"])
            if task["status"] == "assigned":
                task = self._change(conn, task, actor, "execution_started", "Start pure adapter execution",
                                    status="in_progress")
            try:
                output = self.adapters[agent["adapter"]].execute(
                    dict(task), idempotency_key=str(task["id"]))
                self._validate_output(output)
                # Capture time belongs to the service, never untrusted adapter data.
                evidence = [{**item, "captured_at": datetime.now(timezone.utc).isoformat()}
                            for item in output.evidence]
            except Exception:
                failure = "adapter_failed"
                task = self._change(conn, task, execution_actor, "execution_failed",
                                    "Adapter failed; no result accepted; explicit retry required", status="blocked")
                self._receipt(conn, task, agent, "failed", None, None, failure)
            else:
                task = self._change(conn, task, execution_actor, "result_submitted",
                                    "Persist structured result and evidence for human review", status="review",
                                    result=Jsonb(output.result), evidence=Jsonb(evidence))
                self._receipt(conn, task, agent, "succeeded", output.result, evidence, None)
                result = {"task_id": task["id"], "replayed": False,
                          "result": output.result, "evidence": evidence}
        if failure:
            raise ExecutionFailed("Adapter failed safely; task is blocked (see audit history)")
        return result

    @staticmethod
    def _validate_output(output):
        if not isinstance(output, AdapterOutput) or not isinstance(output.result, dict):
            raise InvalidInput("Adapter must return a structured JSON object")
        if not isinstance(output.evidence, list) or not output.evidence:
            raise InvalidInput("Adapter must provide evidence")
        for item in output.evidence:
            if not isinstance(item, dict):
                raise InvalidInput("Evidence must be an object")
            nonempty(item.get("reference"), "evidence.reference")
            nonempty(item.get("note"), "evidence.note")
        json.dumps([output.result, output.evidence], allow_nan=False)

    @staticmethod
    def _receipt(conn, task, agent, status, result, evidence, error):
        conn.execute("""INSERT INTO executions
            (task_id, agent_id, status, attempts, result, evidence, error_code)
            VALUES (%s, %s, %s, 1, %s, %s, %s)
            ON CONFLICT (task_id) DO UPDATE SET agent_id = EXCLUDED.agent_id,
            status = EXCLUDED.status, attempts = executions.attempts + 1,
            result = EXCLUDED.result, evidence = EXCLUDED.evidence,
            error_code = EXCLUDED.error_code, updated_at = clock_timestamp()""",
            (task["id"], agent["id"], status, Jsonb(result) if result is not None else None,
             Jsonb(evidence) if evidence is not None else None, error))
