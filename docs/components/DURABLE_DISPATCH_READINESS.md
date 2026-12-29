# Durable dispatch foundation — 2026-10-28

This is an implemented, PostgreSQL-backed asynchronous dispatch rehearsal. It
extends the existing BD outbox and reuses current message versions, exact owner
approvals, Core tasks and BD audit. It does not implement live Apollo sending.
The original synthetic schema/domain restrictions remain in force.

## Observable behavior

1. `prepare` checks the exact current approval, immutable message payload,
   recipient, sender, eligibility and company/sequence gates. It durably stages
   the existing payload and digest without invoking any transport.
2. `run` rechecks those gates and atomically claims exactly one attempt under
   the common company lock. The claim commits before the simulator is called.
   Concurrent workers see the claim and cannot submit again.
3. Synthetic queue acceptance is stored as `simulated_accepted`. It does not
   mark the message sent or complete the approval task. Timeouts, invalid
   acknowledgements and exceptions become `uncertain`, with a durable Core
   exception task. Raw exception/provider text is not persisted.
4. A process crash or database outage after submission leaves the committed
   claim available for recovery. An expired 60-second lease becomes uncertain,
   never eligible for resubmission. Expiry is not evidence that no send occurred.
5. Explicit synthetic status observations bind the transport key, digest,
   recipient, sender and provider message ID. Reconciled `simulated_sent`
   completes the existing Core approval task and permits the existing synthetic
   inbound-reply workflow. Terminal replay is idempotent; contradictory explicit
   observations are rejected.
6. A confirmed negative observation does not rearm the old attempt or approval.
   A revised message needs its own approval and intent. Unresolved attempts
   prevent revision. A late acknowledgement contradicting a negative result
   preserves the old attempt, cancels any newly prepared version and creates new
   attention work even if an earlier exception was already resolved.

## Stops and races

Company takeover, suppression, recorded reply and meeting booking cancel all
prepared asynchronous intents and flag in-flight/uncertain/accepted ones. A
late receipt is retained but cannot rewind takeover, suppression or lifecycle.
The exception task remains visible for investigation. Local stops cannot retract
a transport invocation already in flight; cancellation at the real provider
boundary still needs an independently tested implementation.

Prepared revisions cancel the old intent. Both dispatch paths reject mixing
legacy simulator execution and asynchronous rehearsal for the same version.
Original migrations 001–003 are unchanged; migration 004 preserves legacy
outbox rows and approval/audit history.

## Run locally

Use a dedicated migrated PostgreSQL test database and the existing owner CLI:

```text
python -m buhhu migrate
python -m buhhu bd dispatch-rehearsal demo
python -m buhhu bd dispatch-rehearsal status MESSAGE_UUID --version 1
```

The demo creates fictional `.invalid` data, records an explicit synthetic owner
approval, stages/submits/reconciles one simulated message, replays submission
without another attempt and records a fictional reply with a durable task.
Output explicitly contains `synthetic: true` and `real_email_transmitted: false`.

Additional commands: `prepare`, `run`, `recover`, and `reconcile` (the last takes
`--receipt-file` and `--source mock://...`). `status` can inspect historical
versions. These are trusted local-owner operations, not an agent-facing API.

## Verification

- Initial targeted queue/migration run: 31 passed in 98.31 seconds.
- Full regression: **269 passed in 781.12 seconds** on isolated local
  PostgreSQL 16.15 and Python 3.12.
- Additional focused run after adding seven reply/meeting cancellation cases
  and retaining both conflicting receipts in audit: **8 passed, 30 deselected
  in 38.28 seconds**. One case overlaps the full run; seven cases are new.
  Together these cover all 276 currently collected tests.
- Includes late conflicting receipts, response-persistence outages, the CLI
  across fresh processes and upgrading an existing outbox.
- The owner CLI demo also ran independently. Result: one attempt, duplicate submission
  blocked, reconciled synthetic send, reply task persisted, company engaged.
- `git diff --check` passed (only existing Windows newline conversion notices).

The separately supplied Gemini parser is not part of the integrated suite.
Its third candidate remains isolated after a reproduced RFC 2231 attachment
nesting limit bypass. No candidate parser has
been copied into production sources.

## Remaining release boundaries

No live sender, live approval action, automatic scheduler or continuous worker is
enabled. Apollo sender flags/actual readback, exact content release, provider
status and cancellation need owned-account tests. Existing simulation grants
are never converted into live authority. Terms/attachments keep their previous
synthetic path and are explicitly rejected by this rehearsal.

Gmail authorization and durable inbound reconciliation, Attio record scopes/sync,
real Sweep/Guardian runtime, cadence/DST policy, Action Center UI and actual
notifications remain separate work. This component is a foundation for that
process, not evidence the entire BD engine is operational.
