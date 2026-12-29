# Action Center — reviewed view and Core projection

Implemented 2026-10-28. Gemini supplied the renderer, renderer tests and fictional
example JSON. Codex reviewed all three, ran the supplied tests and independent
probes, corrected validation/layout issues and added the database projection.

## What works

- Read-only snapshot from existing Core tasks, immutable BD message versions,
  research provenance, replies and durable dispatch exceptions.
- Exact sender, recipient, subject, body, version and digest displayed together.
- Pending review, blocked work and waiting states remain distinct. An already
  approved message is not presented as needing another generic approval.
- Unknown identities stay unknown. Automatic research awaiting import is shown
  as waiting, not a new mandatory founder-intake gate.
- Repeatable-read, read-only PostgreSQL transaction; owner-only trusted CLI.
  Rendering does not mutate tasks, approvals, messages, provider state or audit.
- Escaped text, no active decision/send controls, no scripts, no external assets,
  non-clickable source references, responsive layout and visible audit details.

Export after configuring the existing local owner CLI database:

```text
python -m buhhu bd action-center --output path/to/action-center.html
```

This is a static snapshot, not a continuously updating web application.
It covers message review/revisions, replies, dispatch exceptions and automatic
research work. It does not claim to list every Operations or commercial task.
Unsupported oversized content/provenance fails explicitly rather than silently
discarding pending work or altering the approved message.

## Corrections to the generated contribution

- Safe validation errors for wrong enum types instead of unhashable TypeError.
- Full UUID/digest matching; trailing newlines no longer bypass validation.
- Timestamp control checks; no malformed timestamp content enters the HTML.
- Wrapping of long identities/headers at mobile widths and improved contrast.
- Readable Polish status labels and a simpler read-only notice.
- Empty view no longer claims all business processes are current.
- Fictional example copy no longer introduces unagreed service/legal-name rules.

No business-policy additions from Gemini were adopted. Existing Core approvals,
eligibility gates, suppression and lifecycle remain the authority.

## Verification and artifact

- Supplied Gemini tests: 15 passed in isolation before integration.
- Integrated focused run: **93 passed in 33.78 seconds**, covering original and
  independent renderer tests, PostgreSQL projection, offline inbound parser and
  existing BD CLI journeys. Final projection verification: **11 passed in
  26.99 seconds**, including the added regression preventing a founder triage
  gate on automatic research and refusal to display mismatched Core task copy.
- Browser preview inspected at desktop default 1280px and mobile 360px. Four
  cards rendered; no horizontal page overflow at 360px; no forms/scripts/active
  action controls. Mobile viewport reset after inspection.
- Real persisted synthetic demonstration: 2 needs-review, 1 blocked and 1 waiting.
  These are actual records in the local test schema, not a hard-coded screenshot.
- The public preview is generated from the existing fictional snapshot in examples/.

## Remaining work

Backend progress after the read-only view: review_actions.submit_message_review
now requires message/task IDs, both versions and exact payload digest. BDService
checks that context inside its existing decision transaction. Stale views,
changed Core tasks, missing context and repeated submissions cannot create a
new grant. Owner authentication remains required; this bridge is not itself a
web endpoint. Review/selected existing approval regressions: 22 passed in 64.90s.
The bound context also pins the action. The current mail-only bridge cannot
approve a ToB dispatch without its document-review surface. Follow-up action
binding/ToB exclusion checks: 4 passed in 12.94s. Existing trusted CLI behavior
and the separately reviewed synthetic terms workflow remain unchanged.

Local browser approval/rejection/change-request controls are now connected through
review_server.py to the existing Core/BD decision bridge. The public standalone
renderer remains read-only. This was the earlier component checkpoint. Neither the standalone renderer nor the synthetic review surface sends messages. See the main README for the later integration boundaries.
