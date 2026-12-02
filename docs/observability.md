# Observability (Phase 8)

NexusAI can answer three questions at any time: **is it healthy** (metrics and alerts), **why is this request slow or failing** (traces and logs joined by one ID), and **what is AI costing and doing for each organization** (AI metrics and the in-app Observability page).

## The three signals

| Signal | What | Where |
|---|---|---|
| Metrics | Prometheus counters and histograms from the API (`/metrics`) and the worker (port 9101) | Prometheus, Grafana dashboard "NexusAI overview", 12 alert rules |
| Traces | OpenTelemetry spans exported over OTLP/HTTP | Jaeger (or any OTLP backend: Tempo, an OpenTelemetry Collector, a vendor) |
| Logs | One JSON object per line with `request_id`, `trace_id` and `span_id` | stdout (any log platform) |

Every API response carries `X-Request-ID`, and `X-Trace-ID` when tracing is on, so a user's error report leads straight to the trace and its log lines.

## One trace, end to end

A trace follows the work across processes, not just inside one request:

```mermaid
flowchart LR
    R[POST /documents<br/>API span] --> J[(ingestion_jobs.traceparent)]
    J --> W[ingestion.job<br/>worker span]
    W --> E[(events.traceparent)]
    E --> C[event.webhook document.processed<br/>worker span]
    C -->|traceparent header| X[Customer webhook]
    A[POST /approvals/id/approve] --> T[agent.tool.create_ticket] --> S[connector.servicenow.create_incident] -->|traceparent header| SN[ServiceNow]
```

- The request that queues work stores its W3C `traceparent` with the job (`ingestion_jobs`) or event (`events`), so the worker's spans **join the original trace** instead of starting a new one.
- Outbound calls (connectors, webhooks) send a `traceparent` header, so the other system can join the trace too.
- Database queries become child spans with placeholders only, never bound values (no document text or emails in traces).

Spans recorded: one server span per request (named by route template), `rag.retrieve`, `rag.answer`, `llm.chat` (model, tokens, estimated cost), `agent.plan`, `agent.execute`, `agent.tool.<tool>`, `connector.<kind>.<operation>` (attempts, outcome), `ingestion.job`, `event.<consumer> <type>`, `incident.investigate`, plus database and HTTP client spans.

## Metrics

Label values are bounded on purpose: route **templates** (never raw paths with IDs), model names and outcomes. No user, organization or document identifiers, which would leak data and create one series per entity.

| Metric | Labels | Use |
|---|---|---|
| `nexus_http_requests_total`, `nexus_http_request_duration_seconds` | method, route, status | Traffic, errors, latency |
| `nexus_rag_questions_total` | outcome (answered, no_evidence) | Answer rate |
| `nexus_rag_stage_duration_seconds` | stage (retrieve, answer) | Where AI Chat spends time |
| `nexus_llm_requests_total`, `nexus_llm_request_duration_seconds` | model, purpose (answer, plan, incident), outcome | Provider reliability and latency |
| `nexus_llm_tokens_total`, `nexus_llm_cost_usd_total` | model, direction | Usage and **estimated** spend |
| `nexus_agent_runs_total`, `nexus_agent_steps_total`, `nexus_approvals_total` | status, tool, outcome, decision | Agent outcomes |
| `nexus_connector_calls_total`, `nexus_connector_call_duration_seconds` | kind, operation, outcome | External system health |
| `nexus_ingestion_jobs_total`, `nexus_ingestion_duration_seconds` | outcome | Document processing |
| `nexus_events_published_total`, `nexus_event_deliveries_total` | group, outcome | Event flow |
| `nexus_event_outbox_backlog`, `nexus_event_outbox_oldest_seconds`, `nexus_event_dead_letters` | — | Pipeline health (worker) |
| `nexus_worker_last_loop_timestamp` | — | Worker liveness |

**LLM cost** is estimated from the token counts the provider returns and the prices in `NEXUS_LLM_PRICES_USD_PER_MILLION` (matched by model-name prefix, e.g. `gpt-4o-mini` matches `gpt-4o-mini-2024-07-18`). Models without a price count as $0. It is an estimate for monitoring, not a bill.

## Alerts

`infra/prometheus/alerts.yml` has 12 rules, each with a summary and where to look first: API error rate, slow requests, API down, LLM errors, slow answers, no-evidence spike, daily LLM cost, failing connector, worker down or stuck, events stuck in the outbox, dead letters, ingestion failures. `infra/prometheus/alerts.test.yml` unit-tests three of them with `promtool test rules` (in CI). Thresholds are starting points for a small deployment.

## In-app Observability page

Managers and org admins see their **own organization's** numbers, computed from the database: questions, answered vs. no-evidence rate, latency p50/p95, tokens and estimated cost by model, questions per day, agent runs by status, approvals waiting and median wait, connector success rate and p95 latency, documents by status, failed or retried jobs, and event dead letters. Prometheus and Grafana stay platform-wide and are for operators.

## Running it locally

```bash
# .env
NEXUS_OTEL_EXPORTER_OTLP_ENDPOINT=http://jaeger:4318

docker compose --profile observability up --build
```

- Grafana: http://localhost:3000 (admin / admin locally): dashboard **NexusAI → NexusAI overview**
- Prometheus: http://localhost:9090 (Alerts tab shows the rules)
- Jaeger: http://localhost:16686 (services `nexusai-api` and `nexusai-worker`)

## Security

- `/metrics` is not routed by the public proxy (nginx only forwards `/api`), so only Prometheus on the internal network reaches it. Set `NEXUS_METRICS_TOKEN` to also require a Bearer token. The worker's metrics port is internal only.
- Traces never include request bodies, SQL parameters, secrets or tokens. Request IDs, route templates, document IDs and model names are included.
- Grafana's default `admin/admin` is for local use; set `GRAFANA_ADMIN_PASSWORD` anywhere else.

## From signals to investigations

The Incidents page (Phase 9) uses the records behind these signals (connector call log, deliveries, jobs, runs, answers, audit log) as evidence for an investigation. See [`incidents-design.md`](incidents-design.md).

## Honest limits

- The production compose and Kubernetes manifests expose the settings but don't bundle Prometheus, Grafana or Jaeger; on a server you would point `NEXUS_OTEL_EXPORTER_OTLP_ENDPOINT` at your tracing backend and scrape the API with your Prometheus.
- No log shipping (Loki/ELK) is bundled; logs are structured JSON on stdout, ready for one.
- Alertmanager (routing alerts to email/Slack) is not configured; alerts are visible in Prometheus.
- LLM cost is an estimate from configured prices.

## Evidence

- `backend/tests/test_observability.py` (15 tests) and, because tracing is on for the whole suite, every other backend test runs with instrumentation active.
- `frontend/src/test/observability.test.tsx` (4 tests).
- CI: `promtool check config`, `check rules`, `test rules`, and a dashboard check.
- A live run (2 Dec 2026) with the real Jaeger 2.1 and Prometheus 3.1 binaries: the upload trace contained spans from both `nexusai-api` and `nexusai-worker` (upload → ingestion job → event consumer); the approval trace contained the agent tool and the ServiceNow connector call; both Prometheus targets were up, and all 21 dashboard queries ran without errors. See [`testing.md`](testing.md).
