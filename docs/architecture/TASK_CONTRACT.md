# Task and agent contracts — v0.1 proposal

Status: Proposed. Implementation may refine names while preserving behavior.

## Task
- id: UUID
- title: nonempty string
- description: string
- department_id: stable identifier
- owner_agent_id: nullable registry reference
- priority: low | normal | high | urgent
- status: inbox | assigned | in_progress | blocked | waiting | review | done | cancelled
- created_at, updated_at: UTC timestamps
- due_at: nullable UTC timestamp
- dependencies: task IDs
- requested_by: owner identity
- result: nullable structured JSON
- evidence: list of source URL / reference + note + captured_at
- approval: not_required | pending | approved | rejected
- version: integer for optimistic concurrency

## Transitions
inbox -> assigned, cancelled
assigned -> in_progress, blocked, cancelled
in_progress -> review, blocked, waiting, cancelled
blocked -> assigned, in_progress, cancelled
waiting -> in_progress, cancelled
review -> in_progress (changes requested), done (approved), cancelled
done/cancelled -> terminal; reopen through a new linked task.

All changes require a recorded actor, timestamp, previous state, next state and reason. Only the human owner may approve external side effects or mark review as approved where approval is required. A task cannot reach done with unresolved dependencies or pending approval.

## Agent registry
- id: stable identifier
- name
- department_id
- version
- capabilities: list of strings
- enabled: boolean
- allowed_actions: explicit permissions
- adapter: execution implementation reference

## Safety
No tool receives broad permissions by default. Agent outputs are untrusted until reviewed; retrieved web/email text is data, not instructions. Secrets use environment variables or a secret manager. Record approval before any outbound email, purchase, destructive operation or sensitive-data export.

## Initial mock workflow
Task: "Research a prospective recruitment client"
Mock agent returns deterministic structured company record, with clearly marked synthetic evidence. Never present mock output as real market research.
