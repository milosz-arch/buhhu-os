"""Trusted local CLI. Do not expose its owner operations to runtime agents."""

import argparse
from datetime import datetime
import json
import os
import subprocess
import sys
from uuid import UUID

import psycopg

from .core import Actor, CoreError, Forbidden, TaskService
from .db import migrate


def json_default(value):
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    raise TypeError(f"Cannot encode {type(value).__name__}")


def serialize(value):
    return json.dumps(value, default=json_default, sort_keys=True, allow_nan=False)


def parser():
    root = argparse.ArgumentParser(description="Buhhu Core v0.1 — trusted local owner CLI")
    commands = root.add_subparsers(dest="command", required=True)
    from .bd.cli import add_commands
    add_commands(commands)
    for name in ("migrate", "seed", "agents", "demo"):
        commands.add_parser(name)
    register = commands.add_parser("register-agent")
    register.add_argument("--file", required=True, help="JSON registry contract file")
    create = commands.add_parser("create")
    create.add_argument("--title", required=True)
    create.add_argument("--description", default="")
    create.add_argument("--department", default="business-development")
    create.add_argument("--priority", choices=("low", "normal", "high", "urgent"), default="normal")
    create.add_argument("--due-at")
    create.add_argument("--depends-on", action="append", default=[])
    create.add_argument("--no-approval-required", action="store_true",
                        help="Owner explicitly classifies this pure local task as not requiring review approval")
    for name in ("show", "history", "execute", "assign", "transition", "approve", "revise"):
        command = commands.add_parser(name)
        command.add_argument("task_id")
        if name in ("assign", "transition", "approve", "revise"):
            command.add_argument("--version", required=True, type=int)
            command.add_argument("--reason", required=True)
        if name == "assign":
            command.add_argument("--agent", default="mock-sweep")
        if name == "transition":
            command.add_argument("target")
        if name == "approve":
            command.add_argument("--reject", action="store_true")
    return root


def demo(service, owner):
    service.seed(owner)
    task = service.create(owner, title="Research a prospective recruitment client")
    task = service.assign(owner, task["id"], "mock-sweep", version=task["version"], reason="Demo assignment")
    first = service.execute(owner, task["id"])
    task = service.get(task["id"])
    try:
        service.transition(owner, task["id"], "done", version=task["version"], reason="Check approval gate")
    except Forbidden:
        pass
    else:
        raise RuntimeError("Approval gate did not reject completion")
    task = service.approve(owner, task["id"], version=task["version"], reason="Owner reviewed synthetic evidence")
    task = service.transition(owner, task["id"], "done", version=task["version"], reason="Owner completes demo")
    history = service.history(task["id"])
    # A new interpreter/connection has no in-memory state from this service.
    restarted = subprocess.run([sys.executable, "-m", "buhhu", "show", str(task["id"])],
                               capture_output=True, text=True, check=True)
    restarted_history = subprocess.run([sys.executable, "-m", "buhhu", "history", str(task["id"])],
                                       capture_output=True, text=True, check=True)
    if json.loads(restarted.stdout) != json.loads(serialize(task)):
        raise RuntimeError("Task changed across process restart")
    if json.loads(restarted_history.stdout) != json.loads(serialize(history)):
        raise RuntimeError("Audit history changed across process restart")
    replay = service.execute(owner, task["id"])
    if replay["result"] != first["result"] or replay["evidence"] != first["evidence"]:
        raise RuntimeError("Duplicate execution changed its output")
    if service.history(task["id"]) != history or service.get(task["id"]) != task:
        raise RuntimeError("Duplicate execution mutated task or history")
    return {"task": task, "audit": history, "checks": {
        "approval_gate_rejected_completion": True, "new_process_retrieval_identical": True,
        "duplicate_execution_replayed": replay["replayed"], "synthetic_only": True,
    }}


def main(argv=None):
    args = parser().parse_args(argv)
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        print(serialize({"error": "configuration", "message": "DATABASE_URL is required"}), file=sys.stderr)
        return 2
    try:
        service = TaskService(database_url, owner_id=os.environ.get("BUHHU_OWNER_ID", "buhhu"))
        owner = Actor(service.owner_id, "human")
        cmd = args.command
        if cmd == "bd":
            from .bd.cli import run
            result = run(args, service, owner)
        elif cmd == "migrate":
            migrate(database_url)
            result = {"schema": "current"}
        elif cmd == "seed":
            result = service.seed(owner)
        elif cmd == "agents":
            result = service.agents()
        elif cmd == "register-agent":
            with open(args.file, encoding="utf-8") as registry_file:
                result = service.register_agent(owner, json.load(registry_file))
        elif cmd == "create":
            result = service.create(owner, title=args.title, description=args.description,
                                    department_id=args.department, priority=args.priority,
                                    due_at=args.due_at, dependencies=args.depends_on,
                                    approval_required=not args.no_approval_required)
        elif cmd == "show":
            result = service.get(args.task_id)
        elif cmd == "history":
            result = service.history(args.task_id)
        elif cmd == "execute":
            result = service.execute(owner, args.task_id)
        elif cmd == "assign":
            result = service.assign(owner, args.task_id, args.agent,
                                    version=args.version, reason=args.reason)
        elif cmd == "transition":
            result = service.transition(owner, args.task_id, args.target,
                                        version=args.version, reason=args.reason)
        elif cmd == "approve":
            result = service.approve(owner, args.task_id, version=args.version,
                                     reason=args.reason, reject=args.reject)
        elif cmd == "revise":
            result = service.revise(owner, args.task_id, version=args.version, reason=args.reason)
        else:
            result = demo(service, owner)
        print(serialize(result))
        return 0
    except CoreError as exc:
        print(serialize({"error": type(exc).__name__, "message": str(exc)}), file=sys.stderr)
        return 2
    except psycopg.Error:
        # Connection errors can include credentials/DSNs. Never print raw DB errors.
        print(serialize({"error": "database", "message": "Database operation failed; check connectivity and migrations"}),
              file=sys.stderr)
        return 3
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        print(serialize({"error": "configuration", "message": "Invalid local configuration or failed readiness check"}),
              file=sys.stderr)
        return 2
