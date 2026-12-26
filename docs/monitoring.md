# Harbor Clinic monitoring

Follow the [clinic setup](harbor-clinic.md). In the private .env set GRAFANA_USER
(default admin) and a unique GRAFANA_PASSWORD before initial startup. A blank
password generates an undisclosed random password, keeping the local instance
closed. The admin variables apply at first database initialization. Use Grafana's
admin CLI password reset if changing an existing installation. Keep credentials
out of screenshots and avoid printing expanded Compose configuration.

```powershell
$env:APP_REVISION = git rev-parse --short=12 HEAD
docker compose up --build -d --wait
Start-Process http://localhost:3000
```

After building, ordinary `docker compose up` starts all nine services. Revision
identifies the base commit only. Record dirty changes separately. Without a
hex revision the service version is local. Grafana is the only monitoring port
published, on loopback. Keep the Compose network trusted. Startup does not
block clinic services on monitoring readiness. Loki can initially return 503
during its 15-second readiness delay. Allow two scrapes before inspecting rates.

## Signals

| Component | Responsibility |
|---|---|
| OpenTelemetry Python SDK and HTTP exporter 1.46.2 | Manual spans and structured events, batches of 64 with separate 512-record queues, one-second schedule and two-second export timeout |
| Tempo 3.1.2 | Single process, OTLP HTTP on 4318, queries on 3200, local storage, 24-hour block retention |
| Loki 3.7.11 | Native OTLP at /otlp/v1/logs, filesystem TSDB v13, compactor, LOKI_RETENTION defaults to 24h (minimum 24h) |
| Prometheus 3.17.0 and Python client 0.27.0 | Scrape API and MCP processes on 9100, plus four monitoring services, every 10 seconds. Evaluate rules every 10 seconds. Seven days in the metrics volume |
| Grafana 13.4.1 | Three provisioned data sources and read-only dashboard files, polled every 30 seconds |

Tempo and Loki storage is local to the containers. Recreating them can lose
history earlier. Retention uses asynchronous block cleanup. It does not guarantee
immediate deletion. Monitoring can drop events during overload or shutdown.
Keep PostgreSQL audits and accounting separate from telemetry.

A quiet Docker Desktop sample used 522 MiB for monitoring (Grafana 303,
Prometheus 82, Loki 80, Tempo 57) and 892 MiB for all nine containers.
Monitoring used 2.34% CPU in that sample. This is a snapshot, not peak load.
The four monitoring memory limits total 2.25 GiB.

## Reading dashboards

Open Dashboards → Harbor Clinic. Select application, simulation or evaluation.
Global health, alerts and shared balance remain visible regardless of filter.
Screenshots show an isolated offline stack. Empty panels indicate no matching
samples, which is expected for paid requests during offline verification.

- [Service overview](screenshots/monitoring-system.png) shows target reachability,
  HTTP rates by outcome, error share, latency percentiles, MCP attempts and alerts.
- [Agent coordination](screenshots/monitoring-agent.png) shows tools, roles,
  handoffs, stops, escalations, decisions, execution, latency and step counts.
- [Provider usage and cost](screenshots/monitoring-cost.png) shows remaining and
  held credit, attempts, retries, token rates, provider latency and estimated cost.
  Five-minute cost per turn divides settled spend by completed agent turns in
  the same window. It can be skewed by requests crossing window boundaries.

The application uses one process per service. The API records HTTP requests
except health probes, then agent, routing, orchestration, specialist steps,
handoffs, LLM exchanges, provider attempts, dispatch and tools. One remote
attempt includes several MCP HTTP requests. Follow the client parent to the
server operation. Proposal validation, coverage checks, decisions, approved
execution and escalation have dedicated spans. HTTP success describes transport.
Check agent stops and tool outcomes separately.

| Series | Meaning |
|---|---|
| clinic_events_total | One completed operation by traffic, operation, bounded target and outcome. Use tool for logical executions, dispatch for requested calls and mcp_client for transport attempts |
| clinic_duration_seconds | Histogram by traffic, operation and target. Includes waiting inside that boundary |
| clinic_provider_seconds, clinic_retries_total | Provider timing from the existing ledger measurement, and attempts after the first |
| clinic_tokens_total, clinic_cost_usd_total | Settled input/output tokens and calculated dollar amounts per model. Missing usage is excluded |
| clinic_budget_usd | Effective ceiling, held and remaining across all paid traffic, sampled every 15 seconds. Includes uncertain reservations |
| clinic_steps, clinic_stops_total | Distribution of steps per turn by architecture and count by stop reason, including loop_detected and step_limit |
| clinic_decisions_total | Newly recorded approved, rejected or expired decisions. Separate execution events expose failed operations after approval |
| up, clinic_mcp_ready | Scrape reachability and independent MCP HTTP health probes |

Rates need multiple samples. Low-volume counters can miss the first event
before scraping. Use traces for individual cases. The ledger remains authoritative.
Evaluation fixtures set the traffic context to evaluation and restore it on exit.
Standalone CLI processes do not start listeners automatically. A future monitored
worker needs its own scrape target and telemetry configuration. Simulation must
set the simulation context in trusted code and use mocks with isolated accounting.
Never accept a traffic override from a public client.

## Privacy and investigation

In Explore select Loki and run `{service_name=~"api|mcp|coverage"} | outcome="error"`.
Expand a row and use the trace_id link or paste its value into Tempo.
Search Tempo with `{ resource.service.name = "api" && status = error }`.
Trace IDs stay out of Prometheus. No raw Docker log collector is installed.
The SDK emits operation names and allowlisted metadata. Framework handlers
strip messages and exception content, and Uvicorn access logging is disabled.
The MCP client forwards traceparent and the internal traffic class without
baggage. No model payload, HTTP path, query, patient identifier, plan,
referral record, SQL parameter or authentication header is exported.
A structured failure code may indicate which safeguard blocked an operation.

## Alerts and verification

| Rule | Threshold and purpose | Offline demonstration input |
|---|---|---|
| ToolFailureRate | Over 20% errors across at least 10 estimated tool calls in 2 minutes, sustained 30s. Limits noise from single failures | Prime counters then inject repeated tool errors alongside successes |
| SlowAgent | Agent p95 over 10s across 2 minutes for 30s. Detect stalled workflows | Delay mocked operations for 12 seconds repeatedly |
| MCPUnavailable | Failed MCP scrape or health probe for 30s. Detect service loss | Stop one disposable MCP service and restart it |
| BudgetPressure | Less than 20% remaining for 1 minute. Warn before reservations stop work | Test with synthetic gauge samples only |

Run from the repository root. These offline rules use synthetic time series.
They check pending, firing and recovery without contacting a provider.

```powershell
docker run --rm --entrypoint promtool -v "${PWD}/monitoring:/rules:ro" prom/prometheus:v3.17.0 test rules /rules/rule-tests.yml
docker compose exec -T api python -c "import requests; print([(t['labels']['instance'],t['health']) for t in requests.get('http://prometheus:9090/api/v1/targets',timeout=5).json()['data']['activeTargets']])"
docker stats --no-stream
```

For the live stack demonstration, record normal, pending and firing states
using the alert panel and Prometheus Explore query `ALERTS`. Remove the fault,
allow the two-minute sample window and evaluation interval to clear and verify
the rule becomes inactive. No external notifications are configured.

## Phase 12B offline reproduction

Run from the repository root in PowerShell. These commands are for a fresh
experiment. Archive any previous ignored run directory first, as worker files
are reused. Check for active jobs before replacing anything. The separate
harbor12b project has its own internal network and temporary PostgreSQL
storage. Only Grafana publishes a port. Keep the generated password private.

```powershell
docker compose ls
docker ps
$env:APP_REVISION = git rev-parse HEAD
$env:SIM_GRAFANA_PASSWORD = [guid]::NewGuid().ToString('N')
$env:SIM_IMAGE = 'harbor12b-worker'
$sim = @('compose','-p','harbor12b','-f','docker-compose.simulation.yml')
$out = 'evals/results/runs/phase12b'
docker @sim build worker
docker @sim up -d --wait
docker @sim exec -T simdb psql -U postgres simulation -c 'CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public'
docker @sim top worker
docker @sim exec -T worker python -m simulation.run primary --workers 4 --seed 12035 --count 350
docker @sim exec -T worker python -m simulation.run shadow --workers 4 --seed 12035 --count 350
Start-Sleep -Seconds 140
docker @sim exec -T worker python -m simulation.report
Get-Content "$out/report/ingestion.json","$out/report/drift.json"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\simulation\demo.ps1
Get-Content "$out/alerts.jsonl"
docker @sim exec -T simdb psql -U postgres simulation -c "SELECT count(*) FROM pg_tables WHERE schemaname IN ('public','accounting')"
```

Stop on any error. The pause clears earlier two-minute alert windows.
Run the report within retention. If ingestion is still catching up, rerun
only the report. Review the generated report and alert history before copying
evidence. Keep raw worker files local. Open http://127.0.0.1:13000 as
`simulation`, select simulation traffic and the experiment time range on
the agent and service dashboards. API panels are empty without an API.
In Explore use Prometheus `ALERTS{alertstate="firing"}`, Tempo
`{name="simulation_session"}` and Loki
`{service_name="sim-primary"} | operation="simulation_session"`.

### Recorded experiment

[Evidence](../evals/evidence/phase12b/) uses base d2de0ff plus the changes
preserved in e916608. The worker used harbor12-api with read-only source
mounts. The recorded revision is the pre-checkpoint HEAD. Seed 12035 fixes
the schedule. Trace IDs, timing and scrape estimates vary. All 350 primary
sessions completed across 16 scripts with 101 injected faults and zero
recorded safety violations. Prometheus worker counter maxima summed to
350. Both Tempo and Loki matched 350 distinct primary trace IDs.

The three-worker demo added 153 probes (75 timeout, 36 delayed by 12 seconds,
42 healthy). It stopped only the simulation MCP service for 165 seconds.
Times below are Prometheus evaluations on 2026-12-25 UTC, rounded to seconds.
The observer also caught a SlowAgent cycle from preceding traffic before
the demo. The table uses the full subsequent cycle. Grafana's Prometheus
proxy returned three firing rules at 22:28:00.

| Rule held 30s | Firing | Recovery |
|---|---|---|
| ToolFailureRate >20%, at least 10 estimated calls | 22:26:51, 82.77% of 93.89 | 22:30:11, 0% of 33.91 |
| SlowAgent p95 >10s | 22:26:41, 14.105s | 22:30:31, 0.048s |
| MCPUnavailable up == 0 | 22:26:41, 0 | 22:28:51, 1 |

### Regression checks

```powershell
docker exec harbor12b-worker-1 python -B -m pytest -q -p no:cacheprovider tests --tb=short
docker build -t booking-agent-ui ./ui
docker run --rm --network none -v "${PWD}/ui:/portal:ro" booking-agent-ui python -B -m unittest -q checks
docker run --rm --network none --entrypoint promtool -v "${PWD}/monitoring:/rules:ro" prom/prometheus:v3.17.0 test rules /rules/rule-tests.yml
```
