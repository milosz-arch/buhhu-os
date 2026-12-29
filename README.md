# Buhhu OS

I wanted to see how much of a one-person business I could run with AI agents without letting them run the business for me.

Getting an agent to prepare an email is the easy part. Making sure the right person receives the exact email I approved, only once, even when an API times out, is considerably harder.

So I built Buhhu. It's the backend and local owner workspace for an experiment I started for [Indavio](https://indavio.co). I'm a technical recruiter who enjoys building his own tools, not a software engineer by profession. I defined the business rules and failure cases, then worked with Claude, Codex and Gemini to build, test and review the implementation.

## What actually works

- A task can be assigned to an agent, reviewed, rejected, revised and retrieved after a restart. PostgreSQL keeps the state, evidence and audit history.
- Research can be imported from Sweep Lab; research alone cannot give anyone permission to contact a prospect.
- An approved message is tied to its exact version, sender, recipient and content. Changing it invalidates that approval.
- A separate, expiring release is needed before a real send. The system records a unique attempt before contacting the provider. A timeout is not permission to try again.
- Apollo handles outreach, Gmail provides read-only reply intake, and Attio holds CRM context. The owner has a local review panel for decisions and unresolved cases.

The interesting bit is that approvals and business state are kept in the database, not in an agent's memory or its conversation history.

```mermaid
flowchart TD
    R[Research evidence] --> T[Durable task and review]
    T --> Q[Company and recipient qualification]
    Q --> D[Exact Apollo draft]
    D --> A{Owner approves}
    A -->|No or changed draft| V[Revise and review again]
    V --> D
    A -->|Yes| G[Separate expiring release]
    G --> C[Durable single-attempt claim]
    C --> S[Apollo request]
    S -->|Uncertain| H[Hold and reconcile]
    S -->|Observed| M[Read back sent identity]
    M --> I[Gmail read-only reply]
    I --> P[Match reply or hold for owner]
    P --> O[Owner takeover and CRM history]
```

This shows the intended workflow, not a claim that every external step has been validated as a complete campaign. The synthetic and live-provider paths remain distinct.

## Try it without connecting an account

The repository includes fictional data, a static read-only [Action Center preview](examples/action_center_preview.html) generated from the existing snapshot, and local rehearsals. Download the HTML and open it in a browser. It contains no real prospect records, active controls or provider calls.

For the backend, use Python 3.11+ and PostgreSQL 16. Docker Compose is included; an existing local PostgreSQL instance also works. From the repository root:

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[test]'
cp .env.example .env
set -a; . ./.env; set +a
docker compose up -d --wait db
buhhu migrate
buhhu seed
buhhu demo
buhhu bd seed
buhhu bd dispatch-rehearsal demo
buhhu bd demo --companies 5
buhhu bd action-center --output action-center.html
```

On Windows use the appropriate virtual environment activation and set the variables in `.env.example` in your shell.

These rehearsals do not send real email. They demonstrate tasks, review, approval, a fictional company journey, single-attempt dispatch, replay and reconciliation. The detailed commands and limitations are in [Usage](docs/USAGE.md).

The local protected review panel can be started without live provider integration:

```sh
python -m buhhu.bd.review_server
```

The program prints the local origin and the path to a private, one-time access file. Open the URL in that file yourself; don't publish the file or the URL. The panel is intentionally a trusted local-owner tool, not a hosted multi-user application.

## Optional integrations

The synthetic workflow needs no API credentials. Real-account setup is deliberately separate. Provide your own identity explicitly and configure your own provider accounts. Windows DPAPI is used for the desktop credential store; the synthetic backend and tests also work on Linux with PostgreSQL.

- Apollo setup: `python -m buhhu.integrations.apollo_setup --email YOUR_EMAIL` (or set `BUHHU_APOLLO_EXPECTED_EMAIL`).
- Attio setup: `python -m buhhu.integrations.windows_token --workspace YOUR_WORKSPACE` (or set `INDAVIO_ATTIO_WORKSPACE_SLUG`).
- Gmail desktop OAuth: `python -m buhhu.integrations.gmail_oauth --email YOUR_EMAIL --client-file YOUR_DESKTOP_CLIENT_JSON`. It requests Gmail read-only access.
- `python -m buhhu.bd.review_server --help` shows explicit live runtime identity and workspace options. Merely configuring credentials or creating a draft does not authorize a send.

Do not use the example database passwords for a real deployment; never commit credentials, private access files or customer data. Live actions still need qualified recipients, exact approval, explicit release and the original policy checks.

## Tests

```sh
docker compose exec -T db createdb -U buhhu buhhu_test
python -m pytest -q
```

Use a dedicated database ending in `_test`, configured via `BUHHU_TEST_DATABASE_URL`. Tests use isolated schemas, fake providers, and a real PostgreSQL service. The CI workflow runs the full suite. They cover permissions, concurrency, retries, uncertain outcomes, identity matching, and the difference between provider acceptance and actual delivery.

## What I wouldn't claim

It's a tested prototype, not a launched lead generation campaign or a production-ready CRM. I documented controlled real-provider checks, but I have not established end-to-end live campaign results. I also cannot make a database transaction atomic with someone else's API. If I cannot establish whether a message has actually been sent, I would rather stop than send it again.

The public edition keeps the application, the synthetic examples and the tests. It deliberately omits private operational history, account identities and unmerged working material.

## License

The original project code is released under the [MIT license](LICENSE). The embedded WebPlus IBM VGA font is separately licensed under CC BY-SA 4.0; see its [attribution](docs/licenses/indavio-vga-font/ATTRIBUTION.md) and [license text](docs/licenses/indavio-vga-font/LICENSE.TXT).
