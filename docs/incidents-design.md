# Incident investigation (Phase 9)

A manager describes a problem ("tickets are not reaching ServiceNow") and picks a time window. NexusAI reads its **own records** for that window, puts what it finds in time order, proposes **possible explanations that must cite that evidence**, finds matching **runbooks** in the organization's documents, and can propose a **remediation ticket that a second person approves**. Nothing is changed automatically.

## The rule this module is built around

**Evidence and hypotheses are never mixed.** They are stored in separate lists, shown in separate sections, and a hypothesis that doesn't cite at least one real evidence item is dropped, whoever wrote it (rules or an LLM).

| | Evidence | Hypothesis |
|---|---|---|
| What it is | A fact read from the database | A possible explanation |
| Who produces it | SQL over the organization's records | The rule analyzer or an LLM |
| ID | `E1`, `E2`, … | `H1`, `H2`, … |
| Points to | The rows it came from (`refs`) | The evidence that supports it (`evidence_ids`) |
| Shown as | "Evidence" (facts) | "Hypotheses: possible explanations, not facts", with confidence and author |

## Flow

```mermaid
flowchart LR
    M[Manager: title + window] --> G[Gather evidence<br/>own records only]
    G --> T[Timeline<br/>each entry cites E#]
    G --> A{Analyzer}
    A -->|rules, default| H[Hypotheses<br/>must cite E#]
    A -->|LLM, optional| V[validate: drop uncited] --> H
    H --> R[Runbook search<br/>normal RAG retrieval]
    H --> P[Propose remediation] --> AR[Agent run: create_ticket] --> AP{Second person approves?}
    AP -->|yes| TK[Ticket in ServiceNow / internal]
    AP -->|no| X[Nothing happens]
```

## Evidence sources

All queries are scoped to the caller's organization and the window (configuration changes also look 2 hours before it, because a bad change usually comes first).

| Kind | Source | What is collected |
|---|---|---|
| `connector_failures` | `integration_calls` | Failed calls per connected system: count out of all calls, operations, HTTP statuses, failure class (auth, rate limited, server, network), retries, last success before the failures, a sample error |
| `connector_unhealthy` | `integrations` | Systems whose last health check failed (marked as **current state**, not part of the window) |
| `event_delivery_failures` | `event_consumptions` + `events` | Deliveries retrying or dead-lettered, per consumer; for webhooks, the subscription name and receiver host |
| `ingestion_failures` | `ingestion_jobs` | Documents that failed or were retried, grouped by error (IDs and numbers normalised so the same error groups together) |
| `agent_failures` | `agent_runs` | Failed runs, the tools that failed, sample step errors |
| `chat_no_evidence` | `messages` | When at least 30% of AI Chat answers (minimum 3) were "no evidence" |
| `chat_latency` | `messages` | When AI Chat p95 latency is at least 2× the previous 7 days |
| `config_change` | `audit_logs` | Integration, webhook subscription, document and user changes |

The timeline is built from the evidence only: one entry at the first occurrence and one at the last, each citing its evidence ID.

## Hypotheses

**Rule analyzer (default, offline).** A fixed set of correlations, each with next checks and a runbook search query:

| Pattern in the evidence | Hypothesis | Confidence |
|---|---|---|
| Most failures of a system are HTTP 401/403 | Credentials rotated, expired or revoked | high with 3+ failures (80%+ auth) or right after a credential change, else medium |
| A credential change shortly before the 401s | "The credentials saved at HH:MM are probably wrong" (cites the change, the failures and the health check) | high |
| Mostly 5xx or timeouts | The system was unavailable or degraded | high if its health check also fails or 5+ failures |
| HTTP 429 | Rate limited | medium |
| Another change to the system within 2 h before the first failure, with no successful call in between | "The change at HH:MM may have caused the failures" | medium |
| Failed agent runs while a system fails | The runs failed because of the system, not the planner | medium |
| Dead-lettered webhook deliveries | The receiver at host X is rejecting deliveries | high |
| Document jobs with the same error | Documents can't be processed; their content is missing from AI Chat | medium |
| Many "no evidence" answers | Questions about topics the documents don't cover (or that failed to process) | low / medium |
| Slower AI Chat | The model provider slowed down | low |

A change that was followed by a successful call isn't blamed: the system still worked after it.

**LLM analyzer (`NEXUS_INCIDENT_ANALYZER=openai`).** The model gets the evidence **summaries and selected attributes only** (no row IDs, user IDs, document text or chat messages) and returns JSON. The output is untrusted: every hypothesis must cite existing evidence IDs (unknown IDs are removed, uncited hypotheses dropped), lengths and counts are capped, and confidence must be low/medium/high. If the model fails or returns unreadable output, the rule analyzer runs instead and the incident says so (`analyzer: "rules (fallback: llm:… failed)"`).

## Runbooks

Each of the top three hypotheses' search queries runs through the **normal retrieval** (tenant filter, the investigator's role, the evidence threshold), so a runbook appears only if it really matches and the investigator is allowed to read it. Passages show which hypotheses they match and link to the document.

## Remediation

"Propose remediation" starts an **agent run with a fixed plan**: one `create_ticket` step whose description contains the window, the evidence, and the chosen hypotheses under the heading **"Hypotheses (NOT confirmed, to investigate)"**. It goes through the same path as any agent action:

- The plan is validated against the tool registry.
- It waits for approval, and **the person who proposed it can't approve it** (separation of duties).
- Approved, it creates the ticket in ServiceNow if connected (internal ticket otherwise), idempotently.
- One active remediation per incident; a rejected, expired or failed one can be proposed again.

## API

Managers and org admins only, own organization only (another organization's incident is 404).

| Method | Path | Purpose |
|---|---|---|
| POST | `/api/v1/incidents` | Open and investigate (`title`, `severity`, `lookback_minutes` or `window_start`/`window_end`, max 168 h) |
| GET | `/api/v1/incidents` | List (filter `?status=open`) |
| GET | `/api/v1/incidents/summary` | Open and resolved counts |
| GET | `/api/v1/incidents/{id}` | Evidence, timeline, hypotheses, runbooks, remediation status |
| POST | `/api/v1/incidents/{id}/investigate` | Investigate again (e.g. after new records arrive) |
| POST | `/api/v1/incidents/{id}/remediation` | Propose the approval-gated ticket (optionally `hypothesis_ids`) |
| POST | `/api/v1/incidents/{id}/resolve` | Close with what fixed it |

Opening, re-investigating, proposing remediation and resolving are audited. `incident.opened` and `incident.resolved` are domain events (Phase 7), so webhook subscribers can follow incidents. Investigations are rate limited per user and traced (`incident.investigate` span).

## Honest limits

- Evidence comes from **NexusAI's own database**, not from Prometheus, Jaeger or log storage. It sees what NexusAI recorded (connector calls, deliveries, jobs, runs, answers, audit), not the internals of other systems.
- The rule analyzer knows the patterns in the table above and nothing else. It correlates; it doesn't prove cause.
- Tested with **synthetic telemetry** (rows written the way the connectors, worker and agents write them) and one live run against the **mock** ServiceNow. The LLM analyzer is tested against a mocked API only.
- Investigation runs inside the request (fast at this scale: a handful of indexed queries per window). Very large windows would need a background job.

## Evidence

- `backend/tests/test_incidents.py` (18 tests) and `frontend/src/test/incidents.test.tsx` (5 tests).
- A live run (2 Dec 2026): real API, worker and mock ServiceNow. Saving a wrong ServiceNow password made two approved agent actions fail with real 401s. The incident found 5 evidence items (the credential change, the 401s, the failing health check, the failed runs), ranked **"The credentials saved for Live ServiceNow at 15:27 UTC are probably wrong"** first with high confidence citing the change, the failures and the health check, matched the uploaded ServiceNow runbook, and its remediation ticket was refused for the proposer (403), approved by the admin after the password was fixed, and created as a real incident in the mock ServiceNow. See [`testing.md`](testing.md).
