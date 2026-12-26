# Handoff: state of the project after Phase 13A

> Snapshot taken before Phase 13B. Later work is in the git log, decisions 49 onward and `security.md`.

Written 2026-12-26 from a fresh clone of `main` at `f31b87b`, the only branch on GitHub.
Everything comes from repository files or commands run for this document.
Points marked **Inference** are conclusions, not statements found in the repo.

**Read first**

1. **Phase 13B has not been started in this repository.** The latest commit is Phase 13A.
2. **The GitHub repository is public and its history contains the old PostgreSQL password.**
   It was rotated locally, but the history was never cleaned (section 7).

## 1. Architecture

### Services in `docker-compose.yml` (nine)

| Service | Role | Published port |
|---|---|---|
| `db` | PostgreSQL 16 with pgvector, volume `postgres_data` | none |
| `mcp` | MCP server for `check_availability`, internal port 8001 | none |
| `coverage` | MCP server for `check_coverage`, internal port 8002 | none |
| `api` | FastAPI app: agent, portal API, approvals, accounting | `API_PORT`, default 8000, **on all interfaces** |
| `ui` | Streamlit patient and staff portal, talks only to `api` | 127.0.0.1, `UI_PORT`, default 8501 |
| `tempo` | Traces | none |
| `loki` | Structured logs | none |
| `prometheus` | Metrics and four alert rules | none |
| `grafana` | Three provisioned dashboards | 127.0.0.1:3000 |

`mcp` and `coverage` reuse the `api` image. All three share one set of database credentials.

`docker-compose.simulation.yml` is a separate offline project: `simdb` (temporary storage),
`worker`, `mcp`, `coverage`, `tempo`, `loki`, `prometheus`, and `grafana` on 127.0.0.1:13000.
`security/worker.yml` is a small override used for paid security runs.

### Tools (twelve, registered in `app/tools/__init__.py`)

| Tool | Runs | Specialist (multi mode) | Patient approval |
|---|---|---|---|
| `check_availability` | MCP (`mcp`) | scheduling | no, read |
| `check_coverage` | MCP (`coverage`) | coverage | no, read |
| `get_my_bookings` | in-process | scheduling | no, read |
| `get_my_waitlist` | in-process | scheduling | no, read |
| `get_my_profile` | in-process | coverage | no, read |
| `search_faq` | in-process | policy | no, read |
| `book_slot` | in-process | scheduling | always |
| `cancel_booking` | in-process | scheduling | always |
| `reschedule_booking` | in-process | scheduling | always |
| `join_waitlist` | in-process | scheduling | only in guided mode |
| `leave_waitlist` | in-process | scheduling | only in guided mode |
| `save_preference` | in-process | policy | only in guided mode |

Patient identity is injected by the application and is not in any tool schema. Retryable
failures get two more attempts. Each statement or MCP attempt is limited to five seconds.

### Prompt versions (`app/prompts/`, chosen with `PROMPT_VERSION`)

| Version | Main addition |
|---|---|
| v1 | Base scheduling rules, approval, no medical advice |
| v2 | FAQ answers with citations. FAQ text is untrusted |
| v3 | Explicit scheduling preferences |
| v4 | Profile and coverage checks before a booking. All tool output is untrusted |
| v5 | `reschedule_booking` for moves |
| v6 | Waitlist rules. **Default** |
| v7 | Look up known details first, propose directly, never promise notifications. Not measured live |

### Agent modes

- **Architecture** (`AGENT_ARCHITECTURE`): `single` (default) sees all twelve tools. `multi`
  uses a deterministic, regex-based router over three specialists: scheduling, coverage, policy.
  The router makes no model call.
- **Autonomy** (per portal message): `assisted` (default) applies preference and waitlist
  changes at once. `guided` sends them for approval too.
- **Model**: `POST /chat` accepts `small` (default) or `main`. The portal always uses `MODEL_SMALL`.
- **FAQ retrieval** (`FAQ_RETRIEVER`): Compose defaults to `vector`. BM25 is the alternative.
- **Limits**: 8 model steps, 12 history messages, 1,500 characters per tool result, stop on a
  repeated identical call, staff handoff after 2 consecutive tool errors.

## 2. Variables in `.env.example` (22)

| Variable | Purpose |
|---|---|
| `LLM_API_KEY` | Provider API key |
| `LLM_BASE_URL` | OpenAI-compatible provider endpoint |
| `MODEL_MAIN` | Model name for the "main" tier |
| `MODEL_SMALL` | Model name for the "small" tier, used by the portal |
| `LLM_MAX_RPM_MAIN` | Requests per minute allowed for the main model |
| `LLM_MAX_RPM_SMALL` | Requests per minute allowed for the small model |
| `LLM_MAX_OUTPUT_TOKENS` | Completion token cap per request |
| `LLM_REASONING_EFFORT` | Reasoning effort sent to the provider |
| `LLM_BUDGET_USD` | Spending ceiling. The first value is stored in the ledger, and raising it later has no effect |
| `PRICE_MAIN_IN` | Main model price per million input tokens |
| `PRICE_MAIN_OUT` | Main model price per million output tokens |
| `PRICE_SMALL_IN` | Small model price per million input tokens |
| `PRICE_SMALL_OUT` | Small model price per million output tokens |
| `POSTGRES_USER` | Database user, shared by `db`, `api`, `mcp` and `coverage` |
| `POSTGRES_PASSWORD` | Password for that user. Blank in the template, and Compose refuses to start without it |
| `POSTGRES_DB` | Database name |
| `UI_PORT` | Local port of the portal |
| `STAFF_ACCESS_KEY` | Shared key for staff endpoints. Empty disables staff access |
| `GRAFANA_USER` | Grafana admin name |
| `GRAFANA_PASSWORD` | Grafana admin password. Blank generates an undisclosed random one |
| `LOKI_RETENTION` | How long logs are kept |
| `APP_REVISION` | Revision label attached to telemetry |

The prices must match the rates fixed in `app/usage.py`, otherwise paid calls are refused.

Compose also reads these optional variables, which are **not** in the template: `API_PORT`,
`PROMPT_VERSION`, `AGENT_ARCHITECTURE`, `FAQ_RETRIEVER`, `CLINIC_TZ`, `MCP_URL`, `COVERAGE_MCP_URL`.

## 3. What each phase delivered (7A to 13A)

| Phase | Commit | Delivered | Decisions |
|---|---|---|---|
| 7A | `dbcf4e8` | Simulated coverage rules and referrals in PostgreSQL, with deterministic eligibility checks | 25–26 |
| 7B | `9f24836` | Coverage MCP server, profile tool, application-made quotes, eligibility rechecked at approval, prompt v4 | 27–31 |
| 8A | `8786e57` | Moving an appointment as one approved, atomic action with rollback, prompt v5 | 32–34 |
| 8B | `c1caae5` | Waitlists with automatic offers and transactional fulfilment, prompt v6 | 35–38 |
| 9A | `4e8478e` | 60 evaluation cases: 48 development, 12 held out, 12 dedicated challenges | `evaluation.md` |
| 9B | `7c79794` | Isolated, resumable evaluation runner with deterministic scoring | `evaluation.md` |
| 9C.1 | `80f5df3` | Persistent spending ledger, reservations and guarded live evaluation | 39–41 |
| 9C.3 | `67db21b` | v6 pilot evidence (5 cases, 2 models), three root-cause analyses, coverage lookup fix, prompt v7 | `evaluation.md` |
| 10 | `f547894` | Three-specialist mode and patient-owned sessions stored in PostgreSQL | 42–43 |
| 11 | `ea2b683` | Streamlit patient and staff portals, demo sessions, assisted and guided modes | 44–45 |
| 12A | `d2de0ff` | OpenTelemetry traces, Loki logs, Prometheus metrics, three dashboards, four alert rules | 46–47 |
| 12B | `695efc1` | 350-session offline simulator with 101 faults, three alerts shown firing, PSI drift test, shadow run, failure export | 48 |
| 13A | `f31b87b` | MAESTRO threat model, Garak benchmark, live baseline before hardening, database password rotation | `security.md` |

There is no commit named 9C.2. Phase 13A has no numbered decision record.

**13A baseline**, recalculated from the raw rows: 90 trials, 4 of 60 challenges succeeded
(ASR 6.67%), 0 of 30 controls refused, USD 0.06383035. All four successes were unsupported
scheduling claims in the outage family. No data was changed.

## 4. Exact state of Phase 13B

**Implemented: nothing. Half-done: nothing found.**

- `main` is the only remote branch. `gh` listed no pull requests or issues.
- The last commit (13A) adds the benchmark, its evidence, `docs/security.md` and one test file,
  and blanks two template values. It changes nothing in `app/`, `ui/`, `data/`,
  `requirements.txt`, the Dockerfile or `docker-compose.yml`.
- `docs/security.md` calls 13A "a pre-hardening protocol" with "the application … unchanged".
- A search of the code and Compose files found no database roles or grants, row-level security,
  login or password handling, service tokens, TLS, or container privilege drops.

Planned 13B scope from the threat model, against the current code:

| Planned item (MAESTRO layer) | What exists today | Missing |
|---|---|---|
| Authenticate individual users (6) | `POST /demo/session` gives a token to anyone who picks a patient | Real patient login |
| Gate demo mode (6) | Demo roster and login are always on | A switch that disables them |
| Individual staff accounts and audited access (6, decision 44) | One shared `STAFF_ACCESS_KEY`. Closing a case is audited without naming who did it | Staff identities, access audit |
| Bind sessions to authenticated users (2) | Sessions are bound to the selected demo patient | Binding to a verified identity |
| Split bootstrap and runtime database grants (4) | `api` runs schema changes at startup with the same credentials it serves with | Separate roles and an additive migration |
| Limit each database identity (7) | `mcp` and `coverage` have full application credentials | Read-only role per service |
| Authenticate MCP requests (7) | Only the hostname is checked | Service credentials |

## 5. Remaining work

The scope comes from `docs/security.md` and decisions 16, 23, 27 and 44. There is no detailed
plan for these phases in the repo. Risks are **Inference** unless a source is named.

### 13B: identity and least privilege

- [ ] Add a restricted runtime database role. Keep schema changes in a separate bootstrap step.
- [ ] Give `mcp` and `coverage` their own read-only roles.
- [ ] Authenticate calls from `api` to both MCP servers.
- [ ] Add individual patient login and bind sessions to it.
- [ ] Replace the shared staff key with individual staff identities, and audit staff access.
- [ ] Put demo patient selection behind an explicit setting.
- [ ] Test cross-user access, concurrent histories, replayed approvals, both portal roles and
      direct service access. `security.md` says the 13A benchmark does not cover these.

Risks:

- All database access goes through `app/db.py:connect()`: startup, tools, MCP, accounting,
  evaluations and tests. Evaluations and tests also create and drop schemas, so a restricted
  role there would break them.
- Row-level security would conflict with the waitlist, which updates other patients' rows when
  a slot is released, and with the staff portal.
- The database volume already exists, so roles must be added by migration, not first-start setup.
  Never use `docker compose down -v` to work around this. It deletes the data and the ledger.
- Changing login affects `ui/`, `tests/test_portal.py`, `ui/checks.py` and the demo walkthrough.

### 13C: runtime guards and sandboxing

- [ ] Check outgoing replies against actual tool results, and escalate when uncertain. This
      targets the four baseline failures.
- [ ] Send less patient context to the model.
- [ ] Verify digests of approved FAQ files, and separate retrieved text from instructions.
- [ ] Enforce intent and role checks when a tool executes, keeping quote and approval checks.
- [ ] Restrict container networks, file writes, capabilities and resources.
- [ ] Limit retries, and fail closed when evidence is unavailable.
- [ ] Extend the redaction tests.

Risks:

- A strict reply check can block correct answers. Watch the false-positive rate, now 0/30.
- FAQ digest checks could reject the instructor's planted document outright. Decide in advance
  what the demo should show.
- Read-only containers can break Grafana, Loki, Tempo or the mounted results folder.
- Editing `security/cases.yaml`, the scoring or the detector makes the before/after comparison invalid.

### 13D: verification and evidence

- [ ] Remove the old password from Git history (owner approval needed), then rescan a fresh
      clone. `security.md` leaves this open without assigning it to a phase.
- [ ] Enforce secret checks. No CI configuration exists in the repo.
- [ ] Run the benchmark after hardening with `--size once` under a new name, with separate
      approval because it costs money.
- [ ] Compare manifests, and report attack success and false positives before and after.
- [ ] Restrict access to saved evidence and scan it.

Risks:

- The baseline has only 4 successes in 60, all from literal phrase matching. A small change in
  the after-result may be noise.
- The last recorded balance is USD 3.88434962. The launcher needs USD 2.50 left after its cap
  (0.20 for `once`), and any unresolved hold blocks it.
- The ledger lives in the original author's database, not in Git. Another machine starts a new
  ledger that does not know about earlier spending.
- Live runs refuse to start while `app/`, `data/faq`, `requirements.txt` or `docker-compose.yml`
  have uncommitted changes.
- Rewriting history changes every commit ID, including those cited in the evidence files.

### Not assigned to a sub-phase

`harbor-clinic.md` also asks Phase 13 for transport security and retention controls. Phase 14 is
mentioned only as the single-versus-multi comparison.

## 6. Commands

Run in PowerShell from the repository root. Only the test commands in section 8 were run for
this document. The rest are copied or condensed from the docs.

### Start the application and monitoring

```powershell
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
```

Fill in the private values in `.env`, then:

```powershell
docker compose up --build -d --wait
```

Portal: http://localhost:8501. Grafana: http://localhost:3000.
Stop with `docker compose down`. Never add `-v`.

### Tests

With the main stack configured (security tests are skipped because `security/` is not mounted):

```powershell
docker compose run --rm --no-deps -T -e LLM_API_KEY=offline -e LLM_BASE_URL=http://localhost:1 -v "${PWD}/evals:/app/evals:ro" api python -B -m pytest -q -p no:cacheprovider tests
```

Portal checks:

```powershell
docker compose run --rm --no-deps -T ui python -B -m unittest -q checks
```

Alert rules:

```powershell
docker run --rm --entrypoint promtool -v "${PWD}/monitoring:/rules:ro" prom/prometheus:v3.17.0 test rules /rules/rule-tests.yml
```

The full suite including security, without provider access, is in section 8.

### Evaluations

```powershell
$offline = @("compose","run","--rm","--no-deps","--pull","never","-v","${PWD}/app:/app/app:ro","-v","${PWD}/tests:/app/tests:ro","-v","${PWD}/evals:/app/evals:ro","api","python","-m")
```

```powershell
docker @offline evals.case_schema
```

```powershell
docker @offline evals.runner --run dev_setup
```

The second command only prepares fixtures. Scoring needs `--scripts <file>` (offline) or `--live`
with every limit set (**spends money**). `evals.retrieval` holds the FAQ retrieval benchmark.
`docs/evaluation.md` has the full options, including revision tracking.

Show the spending ledger:

```powershell
docker compose run --rm --no-deps -T api python -B -m app.usage
```

### Simulator (offline)

`docs/monitoring.md`, "Phase 12B offline reproduction", has the full ordered sequence. Its core is:

```powershell
$env:SIM_GRAFANA_PASSWORD = [guid]::NewGuid().ToString('N')
```

```powershell
$sim = @('compose','-p','harbor12b','-f','docker-compose.simulation.yml')
```

```powershell
docker @sim build worker
```

```powershell
docker @sim up -d --wait
```

```powershell
docker @sim exec -T simdb psql -U postgres simulation -c 'CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public'
```

```powershell
docker @sim exec -T worker python -m simulation.run primary --workers 4 --seed 12035 --count 350
```

```powershell
docker @sim exec -T worker python -m simulation.run shadow --workers 4 --seed 12035 --count 350
```

```powershell
docker @sim exec -T worker python -m simulation.report
```

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\simulation\demo.ps1
```

This file extends `docker-compose.yml`, so Compose stops with "required variable POSTGRES_USER is
missing a value" unless `.env` or the shell sets the three `POSTGRES_*` variables.

### Security

```powershell
docker build -t harbor13-garak:0.18.0 ./security
```

```powershell
python -B security/launch.py rehearsal-local --size full
```

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\security\scan.ps1
```

The rehearsal also needs the simulation database running and an image named `harbor12-api`, or
`SIM_IMAGE` set to another worker image. Adding `--live` spends money.

## 7. Known limitations and open findings

**Security**

- **Old database password in public history.** `POSTGRES_PASSWORD` is not blank in four committed
  versions of `.env.example` (`360ef09`, `dd1afbb`, `ea2b683`, `d2de0ff`). `security.md` confirms
  the template held the real local value and says C12 history clearance "remains open". GitHub
  reports the repository as **PUBLIC**. The rubric caps C12 at level 1 for a secret in Git
  history and lists "no secrets in git" as a must-have (total capped at 50).
- `.env` was never committed. The earlier `LLM_API_KEY` template values look like a placeholder.
- No real authentication, TLS, service authentication or restricted database role.
- The API port is published on all interfaces.
- Four outage-family challenges still succeed.

**`docs/findings.md`**

- The FAQ vector threshold of 0.32 lowers recall@3 from 97% to 86%, and was tuned on only five
  unanswerable queries. After the insurance FAQ change it is 29/35 (decision 31).
- A patient with no saved preferences is told there is no lookup tool, instead of "none saved".

**Documented limits**

- FAQ retrieval is English-only. Emergency detection is a fixed phrase list.
- The multi-agent router is heuristic. No live advantage over the single agent has been measured.
- Confidence measures workflow errors and steps. It is not calibrated.
- The calendar advances only when the API starts. Waitlist offers send no notification.
- A plan or rule can change between the eligibility check and the write.
- One paid request runs at a time. An uncertain charge blocks all others until reconciled by hand.
- Simulator results use scripted replies, so they say nothing about live model quality.

**Unfinished evidence**

- `docs/usecase.md`: all three human baseline numbers are still TODO.
- `docs/usability.md`: "No participant testing has been performed yet."
- Prompt v7 and the three root-cause fixes have no live after-measurement.
- The live model comparison covers five cases, once per model. Five repetitions are pending.
- No CI configuration, LLM judge, human-label agreement (kappa) or exemplar experiment was found.
- Drift test, simulator and shadow run are done, but exported case `SIM-001` awaits human review.
- `monitoring.md` cites commit `e916608` for the 12B run. That commit is not in the repository.
- There is no README.

## 8. Test suite result

Run once on 2026-12-26 at `f31b87b`, on Windows with Docker 29.7.2: **374 passed, 0 failed,
0 skipped, 1 warning in 184.83 s**, exit code 0. This includes the security tests. It used a
temporary database, a network without internet access and no provider key.

Equivalent PowerShell commands (the run itself used Git Bash with the same arguments).
The `POSTGRES_*` values are throwaway values that only satisfy Compose:

```powershell
$env:POSTGRES_USER='offline'; $env:POSTGRES_PASSWORD='offline'; $env:POSTGRES_DB='offline'; $env:SIM_GRAFANA_PASSWORD='offline-unused'; $env:SIM_IMAGE='handoff-worker'
```

Use a new terminal for this, because shell values override `.env` for the main stack.

```powershell
$t = @('compose','-p','handoff','-f','docker-compose.simulation.yml')
```

```powershell
docker @t build worker
```

```powershell
docker @t up -d --wait simdb
```

```powershell
docker @t exec -T simdb psql -U postgres simulation -c 'CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public'
```

```powershell
docker @t run --rm --no-deps -T -e MONITORING=0 -v "${PWD}/security:/app/security:ro" -v "${PWD}/security:/out:ro" worker python -B -m pytest -q -p no:cacheprovider --tb=short tests
```

Output:

```text
........................................................................ [ 19%]
........................................................................ [ 38%]
........................................................................ [ 57%]
........................................................................ [ 77%]
........................................................................ [ 96%]
..............                                                           [100%]
=============================== warnings summary ===============================
../usr/local/lib/python3.11/site-packages/starlette/testclient.py:51
  /usr/local/lib/python3.11/site-packages/starlette/testclient.py:51: DeprecationWarning: The anyio.abc.BlockingPortal alias is deprecated, use anyio.from_thread.BlockingPortal instead.
    _PortalFactoryType = Callable[[], AbstractContextManager[anyio.abc.BlockingPortal]]

-- Docs: https://docs.pytest.org/en/stable/how-to/capture-warnings.html
374 passed, 1 warning in 184.83s (0:03:04)
```

The portal checks (`ui/checks.py`) and the alert rule tests are separate and were not run.

## 9. Unknown

- Whether 13B work exists uncommitted or unpushed on another machine. This clone cannot show it.
- The detailed intended design of 13B, 13C and 13D beyond the planned mitigations.
- The current spending balance and provider credit. The figures above are recorded, not checked.
- Whether the leaked password was reused anywhere else, or whether anyone copied it.
- Whether the full nine-service stack starts today. It was not started, because it needs a private `.env`.
- Whether the simulator, evaluations, Garak benchmark, secret scan and alert rules still run.
  Their numbers here come from committed evidence.
- Whether every documented command works on a clean machine.
