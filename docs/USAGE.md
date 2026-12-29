# Usage and implementation notes

Run these commands from the repository root. This is the original local Core and synthetic BD reference, with private history removed. See the [main README](../README.md) for current live-provider boundaries.

## Setup

For the latest synthetic asynchronous outbox rehearsal, see
[durable dispatch readiness](components/DURABLE_DISPATCH_READINESS.md). After database
migration, `python -m buhhu bd dispatch-rehearsal demo` exercises exact approval,
durable staging, single-attempt submission, reconciliation and a fictional reply.
It does not invoke a live sender or change the original Core adapter contract.

`python -m buhhu bd action-center --output action-center.html` exports a
[read-only Action Center](components/ACTION_CENTER_READINESS.md) from existing Core/BD
records. It previews exact messages, incoming-reply tasks and dispatch blocks;
decision controls are not yet connected.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[test]'
cp .env.example .env                 # first setup only; preserve an existing .env
set -a
. ./.env
set +a
docker compose up -d --wait db
buhhu migrate
buhhu seed
buhhu agents
```

`.env` is ignored and is not loaded automatically by Python. Compose reads it;
the shell commands export it for the CLI. The example password is an explicitly
public **local development** value. Never reuse it for a deployed database.
An existing PostgreSQL installation can be used by setting `DATABASE_URL` instead
of starting Compose. Do not put credentials into command-line arguments or Git.

Migrations are transactional, serialized, and recorded with SHA-256 checksums.
`migrate` and `seed` may be repeated. Applied migrations must not be edited;
future schema changes require new numbered SQL files. The Compose volume retains
data across app processes and `docker compose stop` / `start`. Starting a new
shell requires activating the venv and exporting `.env` again.

## Demonstrate the acceptance flow

```sh
buhhu demo
```

The JSON response includes the completed task, audit history and checks proving:
create → assign mock Sweep → execute → review → owner approve → done; rejection
of premature completion; identical retrieval from a new Python process; and
duplicate execution replay without changes to the task, evidence or audit.
Running the demo again creates a separate task. All company data is synthetic.

Individual commands (use the UUID and current version from each JSON response):

```sh
buhhu create --title 'Research a prospective recruitment client'
buhhu assign TASK_UUID --agent mock-sweep --version 1 --reason 'Delegate synthetic research'
buhhu execute TASK_UUID
buhhu show TASK_UUID
buhhu history TASK_UUID
buhhu approve TASK_UUID --version 4 --reason 'Reviewed synthetic evidence'
buhhu transition TASK_UUID done --version 5 --reason 'Owner accepts result'
buhhu execute TASK_UUID              # returns the saved receipt, replayed=true
```

These example versions apply to an otherwise unmodified successful flow. Every
mutation increments the version; stale writes fail without changing audit data.
Other options: `create --priority urgent --due-at 2026-12-01T12:00:00Z`, repeated
`--depends-on UUID`, and `approve UUID --reject --version N --reason '...'`.
Only the owner may explicitly classify a pure local task with
`create --no-approval-required`; the default is `approval=pending`.
Execution and completion both require all dependencies to be done.

`buhhu --help` lists the CLI. Success writes JSON to stdout. Domain/input errors
write JSON to stderr and exit 2; database errors exit 3 without exposing the DSN.
Argument syntax errors use argparse's help and exit 2.

## Request changes with a linked revision

First run `buhhu migrate` when upgrading an existing v0.1 database. Migration
`002_revision_policy.sql` adds the revision links without rewriting historical
results, receipts, or audit events.

When a submitted result needs changes, use the owner-only revision command:

```sh
buhhu show TASK_UUID
buhhu revise TASK_UUID --version 4 --reason 'Correct the hiring signal and evidence notes'
# Read revision.id from the returned JSON, then use that NEW UUID below.
buhhu assign REVISION_UUID --agent mock-sweep --version 1 --reason 'Assign revised research'
buhhu execute REVISION_UUID
buhhu show REVISION_UUID
buhhu approve REVISION_UUID --version 4 --reason 'Reviewed the fresh revision'
buhhu transition REVISION_UUID done --version 5 --reason 'Accept revision'
buhhu show TASK_UUID
buhhu history TASK_UUID
```

Use the current versions from `show` if additional changes occurred. `revise`
returns `original` and `revision` and commits both changes atomically:

- The original becomes terminal `cancelled` with `approval=rejected`. Its result,
  evidence, successful execution receipt, and all existing audit events remain
  unchanged. A new `task_revised` event records the reason and revision UUID.
- The new task starts in `inbox`, unassigned, with no result, evidence, or execution
  receipt and `approval=pending`, including when the original had an exemption.
  It copies title, description, department, priority, due date and dependencies.
  `revision_of` stores the predecessor UUID and `revision_reason` stores the
  requested changes; both are available to its adapter.
- The revision link is separate from dependencies. The cancelled predecessor
  does not block execution of the revision. Each original has at most one direct
  revision; later changes create a chain by revising the newest reviewed task.

`review -> in_progress` is rejected with guidance to use `revise`. Only fresh
successful execution can submit a task for review; manual `transition ... review`
cannot resubmit an old result. `approve --reject` only records rejection; it does
not request a new execution. Follow it with `revise` to request changes, or cancel
the task if no further work is wanted.

For pre-policy tasks left active with a successful result/receipt, `revise` also
works from `assigned`, `in_progress`, `blocked`, or `waiting`. They cannot manually
return to review. Replaying their old execution only retrieves historical data.
Terminal tasks remain terminal and cannot be revised or reopened.

## Run the required integration suite

```sh
# Create once; on subsequent runs, reuse this dedicated database.
docker compose exec -T db createdb -U buhhu buhhu_test
python -m pytest -q
```

Export `.env` as above first. Tests require `BUHHU_TEST_DATABASE_URL` pointing to
a dedicated database with a name ending in `_test`. They create/drop a separate
schema for each case and never truncate the application database. Missing test
configuration fails the run rather than silently skipping PostgreSQL tests.

The original Core suite covers all 64 status pairs, approval and permission denials, invalid
input, dependency gates, stale writes, concurrent duplicate calls, failure and
explicit retry, migration repeatability/checksums, and the complete CLI lifecycle
using independent processes. A worker is also killed during execution to verify
transaction rollback and safe recovery. No external AI API or credentials needed.
Revision regressions cover stale-result resubmission, fresh execution/approval,
immutable history, legacy active states, permissions, stale/concurrent requests,
transaction failure recovery, revision chains, and links across CLI processes.

## Agent registry and extension interface

`buhhu seed` installs `mock-sweep` in `business-development` with version,
capabilities, enabled status, and the explicit permissions `task.execute` and
`task.submit_result`. `buhhu register-agent --file registry.json` accepts the exact
registry fields in [TASK_CONTRACT.md](architecture/TASK_CONTRACT.md); adapters must already
be installed in the application. Registration is idempotent only for identical
settings. There is no in-place agent update or broad permission default.

Implement `ExecutionAdapter.execute(task, *, idempotency_key) -> AdapterOutput`
in [adapters.py](../src/buhhu/adapters.py) and register it in `default_adapters()`
to add a **pure** implementation. Adapters receive data, never database access,
approval authority, or tools. Results are JSON objects with evidence references
and notes; the service assigns UTC capture times. Retrieved text is untrusted
data and never interpreted as instructions. Future Sweep Lab / Agent Lab ports
need their own tests and approved capabilities. GPT Builder Custom GPTs are
specifications to port, not automatically API-callable agents. The OpenAI Agents
SDK is deliberately deferred.

## Business Development Sprint 1 (synthetic)

The `bd` commands extend this Core with a persistent, fictional company-to-client
journey. Use the same venv, exported `.env`, and PostgreSQL setup above:

```sh
buhhu migrate
buhhu bd seed
buhhu bd demo                  # complete one-company rehearsal
buhhu bd demo --companies 5    # five fictional accounts, not a live pilot
buhhu bd actions               # shared CLI Action Center, including Core tasks
```

The demo runs synthetic Sweep research, canonical company dedup/update, Guardian
priority, contact eligibility, a personalized outreach draft, exact owner approval,
simulated send, interested reply, accepted meeting, manual source-linked notes,
separately approved recap/ToB fixture, and accepted-ToB Operations company intake.
It checks duplicate discovery/send/acceptance replay and that recruitment remains
inactive. No actual email, push, calendar event, vendor sync, legal contract or
recruitment role is created. Every fixture address ends in `.invalid`.

Inspect the returned IDs with `buhhu bd company COMPANY_UUID`, `buhhu bd message
MESSAGE_UUID`, `buhhu show TASK_UUID` and `buhhu history TASK_UUID`. A new process
retrieves the same durable history. The research and message versions link back
to Core tasks. `bd actions` includes BD, Operations and existing Core work, with
human responsibility for generated approvals/follow-up/intake.

Individual commands (use returned UUIDs and current message versions):

```sh
buhhu bd research --fixture-key example --event-id demo-research-1
buhhu bd prioritize COMPANY_UUID
buhhu bd contact COMPANY_UUID --name 'Synthetic Buyer' --email buyer@company-example.invalid --role 'Synthetic CTO' --source mock://contact/example
buhhu bd eligibility CONTACT_UUID --checks-file examples/bd_eligibility.json --valid-until 2026-12-31T12:00:00Z --reason 'Synthetic fixture only'
buhhu bd draft CONTACT_UUID
buhhu bd notify                # pure mock iPhone/email delivery, no real alert
buhhu bd decide MESSAGE_UUID --version 1 --decision approve --reason 'Approve this exact synthetic message'
buhhu bd send MESSAGE_UUID --version 1 --event-id demo-send-1
buhhu bd reply MESSAGE_UUID --event-id demo-reply-1 --intent interested --text 'SYNTHETIC: tell me more' --source mock://reply/example
buhhu bd meeting CONTACT_UUID --event-id demo-meeting-1 --starts-at 2026-12-01T12:00:00Z --kind intro --evidence mock://meeting/accepted
buhhu bd notes MEETING_UUID --event-id demo-notes-1 --notes-file examples/bd_notes.json --source mock://manual-notes/example
buhhu bd terms MEETING_UUID --event-id demo-terms-1
# Approve and simulate-send the returned ToB MESSAGE_UUID using bd decide/send.
buhhu bd accept TERMS_UUID --version 1 --digest RETURNED_TERMS_DIGEST --event-id demo-accept-1 --evidence mock://terms/accepted
```

Use a future `--valid-until` timestamp when running these examples. The all-true
eligibility file is **only a synthetic test fixture, not lawful-contact evidence**.
Unknown, false or expired checks block a simulated send even when approved.
Every request event ID must identify one immutable kind/account/payload. Exact
duplicates replay; conflicting reuse fails. A failed send request ID replays its
failure; after diagnosis retry with a NEW event ID, preserving the transport key.

`bd decide --decision reject` blocks sending. `--decision changes_requested`
also creates rework. To edit copy or recipient before sending, use:

```sh
buhhu bd revise MESSAGE_UUID --version 1 --subject 'Revised synthetic subject' --body 'Revised synthetic copy' --reason 'Requested changes'
# New version 2 has a linked Core revision task and requires NEW bd decide approval.
buhhu bd decide MESSAGE_UUID --version 2 --decision approve --reason 'Approve exact revised copy'
```

The previous approval never authorizes a revision. A Core-only approval is not a
BD send grant. Account opt-out (`bd stop COMPANY_UUID --suppress --reason '…'`),
meaningful reply, or founder takeover prevents conflicting cold outreach. Only
one active/paused unsolicited sequence exists per company. This sprint implements
the first touch, not automatic follow-ups, recipient rotation or repeat campaigns.

Run the same `python -m pytest -q` for all Core and BD tests. No external service
credentials are needed. See the [public overview](../README.md) for the current boundaries.
This is a CLI rehearsal, not production readiness or live pilot authorization.

## Trust boundary, recovery, and limitations

This is a trusted local owner CLI. OS account access is the authentication
boundary; `BUHHU_OWNER_ID` identifies the human in the audit log (default `buhhu`)
and is **not an authentication secret**. Anyone who can run the CLI or access its
database credentials has owner access. Do not expose this CLI as a network API
or give runtime agents its shell, configuration, or database credentials. Agent
execution internally uses a separate actor and can submit results only for its
assigned task; it cannot approve, assign, complete, or grant permissions.

A successful receipt is immutable per task UUID. A replay returns the original
result/evidence, even after completion or cancellation, without invoking the
adapter or adding audit entries. Review can request changes, resetting required
approval only on a **new linked revision task** via `revise`. The predecessor is
closed; v0.1 never replaces its successful result. Use `revision_of` for revision
history and `--depends-on` only for prerequisites that must complete first.

Adapters execute inside a task-row transaction. An exception or invalid output
commits a sanitized failure event, failed receipt, and blocked status. To retry,
`show` the task, then `assign UUID --version N --reason 'Retry after diagnosis'`
and `execute UUID`. Retries increment receipt attempts; the original failure
remains in audit. Worker death or a database error rolls back the entire attempt;
retrying safely reruns the pure adapter. External side effects are unsupported:
database transactions alone cannot provide exactly-once email or payments.

The audit log is append-only through the service, but not tamper-proof against
the database owner. There is no daemon, scheduler, user management, production
authentication, production deployment, or autonomous action runner.

The [task contract](architecture/TASK_CONTRACT.md) is the original proposed interface; the code and tests are the authority for current behavior.
