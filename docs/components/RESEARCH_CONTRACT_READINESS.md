# Research contract validator — reviewed and integrated

Gemini supplied the module and tests. Initial run: 15 passed, 1 failed on depth
counting. Independent probes found canonicalization changing extra provenance
through shared aliases and a constructor override of contact_authority. Codex
fixed these before connecting validation to the existing BD import.

Current behavior: existing bd-research-1 synthetic schema, literal flags,
nonempty observations/assumptions/counterevidence and mock evidence. Existing
company name/domain/reference normalization retained. Additional metadata and
claim formatting preserved. No required legal-entity name, buyer, budget or
service-fit field was introduced. contact_authority is fixed False.

Iterative cycle/type/depth and expanded-size preflight uses O(depth) storage;
acyclic shared structures cannot expand unboundedly before size checks.
Actual UTF-8 JSON encoding is checked incrementally, max 512 KiB; input container
depth max 20 and required lists max 100. Copies use JSON values rather than
preserving aliases, so canonicalizing company fields cannot rewrite a separate
provenance snapshot. Custom objects, nonfinite numbers and invalid Unicode fail
with safe codes.

Core still requires the correct assigned agent and successful persisted execution.
Original persisted research/evidence remain verbatim as provenance; normalized
values only populate the canonical company fields. Validation creates no
contacts, grants or send intents and adds no founder intake gate.

Verification: 29 pure validator/review tests passed in 0.34s. Integrated import,
validator, projection, CLI and selected existing BD regressions: 55 passed in
91.51s, including duplicate import, concurrent discovery, the five-company
rehearsal and exact approval gates.

This validates already persisted synthetic Core output on import. A future model
adapter must also validate output before passing it to Core. Structural validity
is not real-world fact verification. No live research runtime, provider request,
CRM write or paid lookup was enabled.
