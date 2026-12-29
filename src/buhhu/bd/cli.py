"""Local synthetic BD commands. No network clients, credentials or live mode."""

from datetime import timedelta
import json
from uuid import uuid4

from .service import BDService, CHECKS, now


def add_commands(commands):
    root = commands.add_parser("bd", help="Synthetic Business Development Sprint 1")
    sub = root.add_subparsers(dest="bd_command", required=True)
    for name in ("seed", "actions", "notify"):
        sub.add_parser(name)
    demo_parser = sub.add_parser("demo")
    demo_parser.add_argument("--companies", type=int, choices=(1, 5), default=1)
    center = sub.add_parser('action-center', help='Export a read-only synthetic view from existing Core tasks')
    center.add_argument('--output', required=True, help='Destination .html file')
    dispatch = sub.add_parser("dispatch-rehearsal", help="Durable queue on fictional data only; no live sender")
    dispatch_sub = dispatch.add_subparsers(dest="dispatch_command", required=True)
    dispatch_sub.add_parser("demo")
    for action in ("prepare", "run", "status", "recover", "reconcile"):
        command = dispatch_sub.add_parser(action)
        command.add_argument("message_id")
        command.add_argument("--version", type=int, required=True)
        if action == "reconcile":
            command.add_argument("--receipt-file", required=True)
            command.add_argument("--source", required=True)
    research = sub.add_parser("research")
    research.add_argument("--fixture-key", required=True)
    research.add_argument("--event-id", required=True)
    sweep = sub.add_parser("sweep-record", help="Record one owner-run Sweep Lab company assessment for review")
    sweep.add_argument("--file", required=True)
    assessment = sub.add_parser("assessment-record", help="Record an owner-supplied recipient assessment for review")
    assessment.add_argument("--file", required=True)
    sweep_list = sub.add_parser("sweep-list", help="List recorded Sweep Lab research, newest first")
    sweep_list.add_argument("--domain")
    imported = sub.add_parser("import-research")
    imported.add_argument("task_id")
    imported.add_argument("--event-id", required=True)
    for name, identifier in (("company", "company_id"), ("message", "message_id"),
                             ("prioritize", "company_id"), ("stop", "company_id"),
                             ("contact", "company_id"), ("eligibility", "contact_id"),
                             ("draft", "contact_id"), ("decide", "message_id"),
                             ("revise", "message_id"), ("send", "message_id"),
                             ("reply", "message_id"), ("meeting", "contact_id"),
                             ("notes", "meeting_id"), ("cancel-meeting", "meeting_id"),
                             ("terms", "meeting_id"), ("accept", "terms_id")):
        command = sub.add_parser(name)
        command.add_argument(identifier)
        if name in ("decide", "revise", "send", "accept"):
            command.add_argument("--version", type=int, required=True)
        if name in ("send", "reply", "meeting", "notes", "terms", "accept", "cancel-meeting"):
            command.add_argument("--event-id", required=True)
        if name in ("decide", "revise", "stop", "eligibility", "cancel-meeting"):
            command.add_argument("--reason", required=True)
        if name == "contact":
            for field in ("name", "email", "role", "source"):
                command.add_argument(f"--{field}", required=True)
        if name == "eligibility":
            command.add_argument("--checks-file", required=True)
            command.add_argument("--valid-until", required=True)
        if name == "draft":
            command.add_argument("--kind", choices=("cold", "reply", "followup"), default="cold")
        if name in ("draft", "revise"):
            command.add_argument("--subject", required=name == "revise")
            command.add_argument("--body", required=name == "revise")
        if name == "revise":
            command.add_argument("--contact-id")
        if name == "decide":
            command.add_argument("--decision", choices=("approve", "reject", "changes_requested"), required=True)
            command.add_argument("--expires-at")
        if name == "stop":
            command.add_argument("--suppress", action="store_true")
        if name == "reply":
            command.add_argument("--intent", choices=("interested", "negative", "opt_out", "ambiguous", "out_of_office", "bounce"), required=True)
            command.add_argument("--text", required=True)
            command.add_argument("--source", required=True)
        if name == "meeting":
            command.add_argument("--starts-at", required=True)
            command.add_argument("--kind", choices=("intro", "review"), default="intro")
            command.add_argument("--evidence", required=True)
        if name == "notes":
            command.add_argument("--notes-file", required=True)
            command.add_argument("--source", required=True)
        if name == "accept":
            command.add_argument("--digest", required=True)
            command.add_argument("--evidence", required=True)


def read_json(path):
    with open(path, encoding="utf-8") as source:
        return json.load(source)


def run(args, tasks, owner):
    service = BDService(tasks.database_url, tasks=tasks)
    cmd = args.bd_command
    if cmd == 'action-center':
        from pathlib import Path
        from ..core import InvalidInput
        from .action_center import ActionCenter, ActionCenterProjectionError
        target = Path(args.output).resolve()
        if target.suffix.lower() != '.html':
            raise InvalidInput('Action Center output must be an .html file')
        try:
            snapshot, document = ActionCenter(service).render(owner)
        except ActionCenterProjectionError as exc:
            raise InvalidInput(str(exc)) from None
        target.write_text(document, encoding='utf-8')
        return {'output': str(target), 'items': len(snapshot['items']), 'mode': snapshot['mode'], 'read_only': True}
    if cmd == "dispatch-rehearsal":
        from .dispatch import DispatchRehearsal
        queue = DispatchRehearsal(service)
        if args.dispatch_command == "demo":
            return dispatch_demo(service, owner)
        action = {"prepare": queue.prepare, "run": queue.dispatch, "status": queue.get,
                  "recover": queue.recover, "reconcile": queue.reconcile}[args.dispatch_command]
        extra = ({"receipt": read_json(args.receipt_file), "source": args.source}
                 if args.dispatch_command == "reconcile" else {})
        return action(owner, args.message_id, version=args.version, **extra)
    if cmd == "seed":
        return service.seed(owner)
    if cmd == "demo":
        return demo(service, owner, companies=args.companies)
    if cmd == "research":
        return service.research(owner, args.fixture_key, event_id=args.event_id)
    if cmd in ("sweep-record", "sweep-list", "assessment-record"):
        from .sweep_lab import SweepLabResearch
        sweep = SweepLabResearch(tasks)
        if cmd == "assessment-record":
            item = sweep.record_assessment(owner, read_json(args.file))
            return {k: item[k] for k in ("task_id", "status", "approval")}
        if cmd == "sweep-record":
            item = sweep.record(owner, read_json(args.file))
            return {k: item[k] for k in ("task_id", "status", "company", "domain", "classification", "priority_score")}
        return {"items": [{k: i.get(k) for k in ("task_id", "company", "domain", "classification", "priority_score", "research_date", "held")}
                          for i in sweep.recent(owner, domain=args.domain)["items"]]}
    if cmd == "import-research":
        return service.import_research(owner, args.task_id, event_id=args.event_id)
    if cmd == "company":
        return service.company(args.company_id)
    if cmd == "message":
        return service.message(args.message_id)
    if cmd == "prioritize":
        return service.prioritize(owner, args.company_id)
    if cmd == "contact":
        return service.add_contact(owner, args.company_id, name=args.name, email=args.email, role=args.role, source=args.source)
    if cmd == "eligibility":
        return service.eligibility(owner, args.contact_id, checks=read_json(args.checks_file), valid_until=args.valid_until, reason=args.reason)
    if cmd == "draft":
        return service.draft(owner, args.contact_id, kind=args.kind, subject=args.subject, body=args.body)
    if cmd == "decide":
        return service.decide(owner, args.message_id, version=args.version, decision=args.decision, reason=args.reason, expires_at=args.expires_at)
    if cmd == "revise":
        return service.revise(owner, args.message_id, version=args.version, subject=args.subject, body=args.body, reason=args.reason, contact_id=args.contact_id)
    if cmd == "send":
        return service.send(owner, args.message_id, version=args.version, event_id=args.event_id)
    if cmd == "reply":
        return service.reply(owner, args.message_id, event_id=args.event_id, intent=args.intent, text=args.text, source=args.source)
    if cmd == "stop":
        return service.stop(owner, args.company_id, reason=args.reason, suppress=args.suppress)
    if cmd == "meeting":
        return service.meeting(owner, args.contact_id, event_id=args.event_id, starts_at=args.starts_at, kind=args.kind, acceptance_evidence=args.evidence)
    if cmd == "notes":
        return service.notes(owner, args.meeting_id, event_id=args.event_id, notes=read_json(args.notes_file), source=args.source)
    if cmd == "cancel-meeting":
        return service.cancel_meeting(owner, args.meeting_id, event_id=args.event_id, reason=args.reason)
    if cmd == "terms":
        return service.terms(owner, args.meeting_id, event_id=args.event_id)
    if cmd == "accept":
        return service.accept_terms(owner, args.terms_id, version=args.version, document_digest=args.digest, event_id=args.event_id, evidence=args.evidence)
    if cmd == "notify":
        return service.simulate_notifications(owner)
    return service.actions()


def dispatch_demo(service, owner):
    """One reviewable asynchronous journey, using existing Core/BD fixtures."""
    from .dispatch import DispatchRehearsal
    service.seed(owner)
    key = 'dispatch-' + uuid4().hex[:12]
    discovery = service.research(owner, key, event_id=key)
    company = service.company(discovery['company_id'])
    contact = service.add_contact(owner, company['id'], name='Fictional buyer',
                                  email=f"buyer@{company['domain']}", role='Fictional technical owner',
                                  source=f'mock://contact/{key}')
    service.eligibility(owner, contact['id'], checks=dict.fromkeys(CHECKS, True),
                        valid_until=now() + timedelta(days=1), reason='Synthetic demo checks only')
    draft = service.draft(owner, contact['id'])
    service.decide(owner, draft['message_id'], version=1, decision='approve',
                   reason='Owner CLI rehearsal approves exact fictional message only')
    queue = DispatchRehearsal(service)
    prepared = queue.prepare(owner, draft['message_id'], version=1)
    accepted = queue.dispatch(owner, draft['message_id'], version=1)
    repeat = queue.dispatch(owner, draft['message_id'], version=1)
    receipt = {**accepted['receipt'], 'status': 'simulated_sent'}
    reconciled = queue.reconcile(owner, draft['message_id'], version=1,
                                 receipt=receipt, source=f'mock://status/{key}')
    reply = service.reply(owner, draft['message_id'], event_id=f'reply:{key}', intent='interested',
                           text='Fictional reply for the durable dispatch rehearsal', source=f'mock://reply/{key}')
    return {'synthetic': True, 'real_email_transmitted': False,
            'company_id': company['id'], 'message_id': draft['message_id'],
            'approval_task_id': draft['approval_task_id'], 'digest': draft['digest'],
            'states': [prepared['status'], accepted['status'], reconciled['status']],
            'attempts': reconciled['attempts'], 'duplicate_submit_blocked': repeat == accepted,
            'reply_task_id': reply['task_id'], 'company_status': service.company(company['id'])['status']}


def demo(service, owner, *, companies=1):
    service.seed(owner)
    run_id = uuid4().hex[:12]
    results = []
    for index in range(companies):
        key = f"demo-{run_id}-{index}"
        event = lambda name: f"{key}:{name}"
        discovery = service.research(owner, key, event_id=event("research"))
        if service.research(owner, key, event_id=event("research")) != discovery:
            raise RuntimeError("Duplicate discovery did not replay")
        company_id = discovery["company_id"]
        company = service.company(company_id)
        priority = service.prioritize(owner, company_id)
        contact = service.add_contact(owner, company_id, name="Synthetic Buyer", email=f"buyer@{company['domain']}",
                                      role="Technical hiring owner (synthetic)", source=f"mock://contacts/{key}")
        service.eligibility(owner, contact["id"], checks=dict.fromkeys(CHECKS, True), valid_until=now() + timedelta(days=1),
                            reason="Explicit synthetic policy fixture; not a real legal clearance")
        draft = service.draft(owner, contact["id"])
        alerts = service.simulate_notifications(owner)
        service.decide(owner, draft["message_id"], version=1, decision="approve", reason="Synthetic owner approves exact first-contact payload")
        sent = service.send(owner, draft["message_id"], version=1, event_id=event("send"))
        if service.send(owner, draft["message_id"], version=1, event_id=event("send")) != sent:
            raise RuntimeError("Duplicate send did not replay")
        reply = service.reply(owner, draft["message_id"], event_id=event("reply"), intent="interested", text="SYNTHETIC: tell me more",
                              source=f"mock://replies/{key}")
        meeting = service.meeting(owner, contact["id"], event_id=event("meeting"), starts_at=now() + timedelta(days=1),
                                  kind="intro", acceptance_evidence=f"mock://meeting-acceptance/{key}")
        service.notes(owner, meeting["meeting_id"], event_id=event("notes"),
                      notes={"observations": ["Synthetic buyer requests a discussion of recruitment support"],
                             "assumptions": ["No real buying need established"], "next_steps": ["Review synthetic ToB fixture"]},
                      source=f"mock://manual-notes/{key}")
        terms = service.terms(owner, meeting["meeting_id"], event_id=event("terms"))
        service.decide(owner, terms["message_id"], version=1, decision="approve", reason="Owner approves exact synthetic recap and attachment digest")
        service.send(owner, terms["message_id"], version=1, event_id=event("terms-send"))
        client = service.accept_terms(owner, terms["terms_id"], version=1, document_digest=terms["terms_digest"],
                                      event_id=event("accept"), evidence=f"mock://accepted-terms/{key}")
        if service.accept_terms(owner, terms["terms_id"], version=1, document_digest=terms["terms_digest"],
                                event_id=event("accept"), evidence=f"mock://accepted-terms/{key}") != client:
            raise RuntimeError("Duplicate acceptance did not replay")
        snapshot = service.company(company_id)
        if len(snapshot["clients"]) != 1 or client["recruitment_active"] is not False:
            raise RuntimeError("Company intake must not duplicate clients or activate recruitment")
        if snapshot["sequences"][0]["status"] != "stopped":
            raise RuntimeError("Cold sequence did not stop on reply")
        results.append({"company_id": company_id, "research_task_id": discovery["source_task_id"], "priority": priority,
                        "message": draft, "simulated_receipt": sent, "reply": reply, "meeting": meeting,
                        "terms": terms, "operations_client": client, "simulated_alerts": alerts,
                        "checks": {"duplicate_send_replayed": True, "duplicate_acceptance_replayed": True,
                                   "one_client_created": True, "no_recruitment_role_activated": True}})
    return {"synthetic": True, "real_email_transmitted": False, "companies": companies, "journeys": results,
            "live_integrations": "NONE; manual synthetic notes and pure simulated mail/alerts only"}
