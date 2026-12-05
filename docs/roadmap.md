# NexusAI: Plan, Feasibility and Roadmap

This document is the "before we write code" plan for NexusAI. It is kept up to date as phases land, so it doubles as the honest status of the project.

---

## 1. Feasibility assessment

**Verdict: feasible as a portfolio implementation, if built in phases and scoped honestly.**

| Area | Feasibility | Notes |
|---|---|---|
| Auth, RBAC, multi-tenancy | High | Standard FastAPI + JWT + row-level tenant scoping. Tenant isolation is the part to test hardest. |
| Document ingestion + pgvector | High | Text extraction for PDF/DOCX/TXT/CSV/MD is well supported in Python. Background workers keep uploads non-blocking. |
| Hybrid RAG (vector + keyword + rerank) | High | pgvector + PostgreSQL full-text search covers both retrieval modes in one database. Reranking can use a local cross-encoder or an LLM. |
| LangGraph agents + human approval | Medium | The state machine is straightforward; the hard part is safe tool design (no free-form SQL, no shell). |
| Enterprise connectors | Medium | Built against **mock** Salesforce / ServiceNow / Microsoft Graph services with synthetic data. Real accounts are out of scope unless actually configured. |
| Kafka | Medium | Justified only for the event log between ingestion, agents and audit. Redis queues cover simpler background jobs. Kafka is optional in local dev. |
| Observability (OTel, Prometheus, Grafana) | High | All run locally in Docker Compose. |
| AWS deployment | Medium | Terraform written and tested with mocked providers (Phase 10); applying it needs an AWS account. |
| AI incident investigation | Medium | Works on synthetic telemetry. Must separate observed evidence from AI hypotheses. |

**Main risks and mitigations**

- *Scope creep*: 10 modules is a lot. Each phase ends with a working, tested slice, so the project is useful even if later phases slip.
- *LLM cost and availability*: a provider interface with a deterministic **fake provider** keeps tests and demos runnable without API keys.
- *Over-engineering*: each technology is introduced only in the phase where it solves a real requirement (see the phase table).
- *Honesty on the resume*: the feature verification matrix (Section 9) is filled in only from real test runs.

---

## 2. Final architecture

See [`architecture.md`](architecture.md) for the full diagram and component responsibilities.

Summary:

- **Modular monolith** in FastAPI, split into bounded modules (auth, documents, rag, agents, integrations, workflows, audit, observability). One deployable keeps local development simple; module boundaries keep a later split into services possible.
- **Separate worker process** (same codebase) for ingestion, embeddings and long-running agent runs.
- **PostgreSQL + pgvector** as the system of record and vector store; **Redis** for queues, rate limits and caching; **Kafka** only for the domain event log.
- **React + TypeScript** single-page app talking to the REST API.
- **OpenTelemetry** traces and metrics from API, worker and AI calls into Prometheus/Grafana (plus a trace backend).

---

## 3. Repository structure (target)

```
nexusai/
├── backend/
│   ├── app/
│   │   ├── main.py                 # app factory, middleware, routers
│   │   ├── core/                   # config, logging, security, middleware
│   │   ├── db/                     # engine, session, base model
│   │   ├── api/                    # HTTP routers (thin)
│   │   ├── modules/
│   │   │   ├── auth/               # users, orgs, roles, JWT, RBAC   (Phase 2)
│   │   │   ├── documents/          # upload, parsing, chunking        (Phase 3)
│   │   │   ├── rag/                # retrieval, rerank, answer        (Phase 4)
│   │   │   ├── agents/             # LangGraph graphs, tools          (Phase 5)
│   │   │   ├── workflows/          # approvals, workflow runs         (Phase 5)
│   │   │   ├── integrations/       # connector framework, mocks       (Phase 6)
│   │   │   ├── events/             # event schemas, bus, DLQ          (Phase 7)
│   │   │   ├── audit/              # audit log                        (Phase 2+)
│   │   │   └── incidents/          # AI incident investigation        (Phase 9)
│   │   ├── llm/                    # provider interface + providers   (Phase 4)
│   │   └── worker/                 # background worker entrypoint     (Phase 3)
│   ├── alembic/                    # migrations
│   ├── tests/                      # unit / integration / reliability
│   ├── Dockerfile
│   └── pyproject.toml
├── frontend/
│   ├── src/
│   │   ├── api/                    # typed API client
│   │   ├── components/             # design system + layout
│   │   ├── pages/                  # one folder per page
│   │   └── test/
│   ├── Dockerfile
│   └── package.json
├── infra/                          # prometheus, grafana, otel collector, terraform (later)
├── docs/
├── .github/workflows/ci.yml
├── docker-compose.yml
└── .env.example
```

---

## 4. Database design proposal

All business tables carry `organization_id` (tenant key) and are queried through a tenant-scoped repository layer. Full ER diagram and design decisions: [`database-design.md`](database-design.md).

| Table | Key columns | Introduced |
|---|---|---|
| organizations | id, name, slug (unique), is_active, created_at | Phase 2 ✅ |
| users | id, organization_id FK, email (unique), password_hash, role, is_active | Phase 2 ✅ |
| (roles) | stored as a constrained `role` column on users, see `database-design.md` | Phase 2 ✅ |
| refresh_tokens | id, user_id, family_id, token_hash, expires_at, revoked_at | Phase 2 ✅ |
| audit_logs | id, organization_id, actor_id, action, target, ip, request_id, details JSONB, created_at | Phase 2 ✅ |
| documents | id, organization_id, uploaded_by, title, file_type, min_role, status, current_version, chunk_count | Phase 3 ✅ |
| document_versions | id, document_id, version, storage_key, sha256 (unique per org), size | Phase 3 ✅ |
| document_chunks | id, document_id, version_id, organization_id, chunk_index, content, pages, tsv (tsvector), embedding (vector) | Phase 3 ✅ |
| ingestion_jobs | id, document_id, version_id, status, attempts, run_after, locked_at | Phase 3 ✅ |
| conversations / messages | id, organization_id, user_id; message role, content, status, citations JSONB, model, tokens, latency | Phase 4 ✅ |
| (agent / tool definitions) | tools are a code registry with schemas, not a table: see `docs/agents-design.md` | Phase 5 ✅ |
| agent_runs | id, organization_id, requested_by, request, status, planner, steps JSONB, summary | Phase 5 ✅ |
| approval_requests | id, agent_run_id (unique), actions JSONB snapshot, status, requested_by, decided_by, comment, expires_at | Phase 5 ✅ |
| tickets / outbox_messages | records created by approved actions, unique per (run, step) | Phase 5 ✅ |
| integrations | kind, base_url, config JSONB, secrets **encrypted**, webhook secret (encrypted), status, health | Phase 6 ✅ |
| integration_calls / webhook_events | call log (outcome, attempts, latency); received webhooks (unique event id) | Phase 6 ✅ |
| events / event_consumptions | outbox + event log (type, version, payload JSONB, published_at); per-consumer status, attempts, dead letters. See `events-design.md` | Phase 7 ✅ |
| event_daily_counts / webhook_subscriptions | daily activity per type; outbound webhook endpoints (secret encrypted) | Phase 7 ✅ |
| incidents | id, organization_id, title, timeline JSONB, evidence JSONB, hypotheses JSONB | Phase 9 |

Key decisions:

- **UUID primary keys** (no guessable sequential IDs across tenants).
- **Composite indexes starting with `organization_id`** on every tenant table.
- **Unique `(organization_id, sha256)`** on document versions for duplicate detection.
- **HNSW index** on `document_chunks.embedding` and a **GIN index** on `tsv` for hybrid retrieval.
- **Unique `idempotency_key`** on events so replays never create duplicate business actions.

---

## 5. Development phases

| Phase | Goal | Key technologies introduced |
|---|---|---|
| **1. Foundation** | Repo, FastAPI, React, PostgreSQL, Docker Compose, config, health checks, tests, CI, docs | FastAPI, SQLAlchemy (async), Alembic, Vite, React, Tailwind, TanStack Query |
| 2. Auth & tenancy | Registration, login, JWT + refresh, RBAC, orgs, tenant isolation, audit log | passlib/argon2, PyJWT |
| 3. Document intelligence | Upload, validation, parsing, chunking, embeddings, status tracking, dedupe, worker | pgvector, Redis, background worker |
| 4. RAG engine | Hybrid retrieval, permission filtering, reranking, citations, "no evidence" handling, conversations | LLM provider interface, embeddings |
| 5. Agents + approvals | LangGraph state machine, safe tools, human-in-the-loop approvals | LangGraph |
| 6. Integrations | Connector framework, mock Salesforce/ServiceNow/Graph, webhooks, retries, rate limits | httpx, HMAC webhook verification |
| 7. Events | Event schemas, idempotency, retries, dead-letter handling | Transactional outbox, Redis Streams consumer groups (Kafka not justified at this scale) |
| 8. Observability ✅ | Traces, metrics, AI metrics (tokens, cost, latency), dashboards | OpenTelemetry (Jaeger), Prometheus, Grafana |
| 9. Incident investigation | Evidence gathering, timeline, hypotheses, runbook retrieval, approval-gated remediation | builds on 4, 5, 8 |
| 10. Enterprise UI + hardening | **Part 1 done:** AWS Terraform, production stack with HTTPS, CI/CD with rollback, Kubernetes, security scans, threat model. **Part 2 done:** email verification, password reset, MFA/SSO, malware scanning, load tests, remaining pages, interview pack | Terraform/OpenTofu, Caddy, Kubernetes (Kustomize, kind), Checkov, Trivy, OWASP ZAP; later Locust |

---

## 6. Dependencies and prerequisites

On your machine:

- **Docker Desktop** (or Docker Engine + Compose v2)
- **Python 3.12+** (3.13 is used in CI)
- **Node.js 20+** (22 recommended)
- **Git** and a GitHub account
- Later phases: an LLM API key (OpenAI or Anthropic). Not needed until Phase 4; a fake provider keeps everything runnable without one.

---

## 7. Milestones

| Milestone | Done when |
|---|---|
| M1: Foundation | `docker compose up` starts db, backend, frontend; health page shows the database is reachable; CI green |
| M2: Secure multi-tenant API | Tenant isolation tests prove org A cannot read org B's data |
| M3: Documents searchable | A PDF upload is parsed, chunked and embedded in the background, with status visible in the UI |
| M4: Cited answers | Questions return answers with clickable citations; unanswerable questions say so |
| M5: Safe agents | "Create ticket + notify customer" runs end to end with approval |
| M6: Connected systems | Mock connectors pass failure tests (timeouts, 429s, bad webhooks) |
| M7: Reliable events | Duplicate events are processed exactly once at the business level |
| M8: Observable | One request is traceable through API → RAG → agent → connector |
| M9: Investigations | Incident module produces a timeline with evidence clearly separated from hypotheses |
| M10: Portfolio ready | Verification matrix complete, README with screenshots, demo script, resume bullets from verified features |

---

## 8. Feature status

| Feature | Status |
|---|---|
| Repository foundation | ✅ Implemented (Phase 1) |
| FastAPI app factory, config, structured logging, request IDs | ✅ Implemented (Phase 1) |
| PostgreSQL connection + Alembic migrations | ✅ Implemented (Phase 1) |
| Liveness / readiness health checks | ✅ Implemented (Phase 1) |
| React + TypeScript dashboard shell with live system status | ✅ Implemented (Phase 1) |
| Docker Compose (db, backend, frontend) | ✅ Implemented (Phase 1), verified in CI |
| GitHub Actions CI (lint, tests, dependency audit, Docker stack health) | ✅ Implemented (Phase 1) |
| Registration, login, logout, JWT access tokens, rotating refresh tokens with reuse detection | ✅ Implemented (Phase 2) |
| Roles (super admin, org admin, manager, employee) enforced server-side | ✅ Implemented (Phase 2) |
| Multi-tenant isolation (organization-scoped queries, 404 for foreign IDs) | ✅ Implemented (Phase 2) |
| User management (add, change role, deactivate) | ✅ Implemented (Phase 2) |
| Audit log (API + UI) | ✅ Implemented (Phase 2) |
| Super-admin CLI | ✅ Implemented (Phase 2) |
| Login and sign-up rate limiting (Redis, fails open) | ✅ Implemented (Phase 3) |
| Document upload with validation, duplicate detection, versions, role-based visibility | ✅ Implemented (Phase 3) |
| Parsing (PDF, DOCX, TXT, CSV, MD), chunking with overlap and page tracking | ✅ Implemented (Phase 3) |
| Embeddings via provider interface (offline hashing provider; OpenAI provider) stored in pgvector | ✅ Implemented (Phase 3). OpenAI provider tested against a mocked API only |
| Background worker (PostgreSQL queue, retries with backoff, crash recovery, superseded jobs) | ✅ Implemented (Phase 3) |
| Documents UI (upload, status, versions, chunks, reprocess, delete) | ✅ Implemented (Phase 3) |
| OCR for scanned PDFs | ⏳ Not planned yet |
| Hybrid search (pgvector + full-text, RRF fusion, permission filtering in SQL, heuristic reranking) | ✅ Implemented (Phase 4) |
| Agent workflows as LangGraph graphs (plan → read-only steps → approval gate → execute → verify) | ✅ Implemented (Phase 5) |
| Safe tool registry (search documents, create ticket, email customer) with strict schemas | ✅ Implemented (Phase 5). Emails are recorded, not sent, until Phase 6 |
| Human approval: exact-action snapshot, separation of duties, expiry, race-safe decisions, audit | ✅ Implemented (Phase 5) |
| Idempotent execution, savepoints, verification and retry | ✅ Implemented (Phase 5) |
| Planners: offline rules (default) and LLM JSON planner with validation | ✅ Implemented (Phase 5). LLM planner tested against a mocked API only |
| Connectors: ServiceNow (incidents), Salesforce (customer lookup, OAuth), email (send) | ✅ Implemented (Phase 6) against **mock services** with synthetic data; not run against real accounts |
| Connector framework: host allowlist (SSRF), timeouts, retries with backoff and Retry-After, idempotency keys, call log | ✅ Implemented (Phase 6) |
| Credentials encrypted at rest, never returned by the API | ✅ Implemented (Phase 6) |
| Signed webhooks (HMAC, timestamp, dedupe) updating tickets | ✅ Implemented (Phase 6) |
| AI Chat with citations, "no evidence" answers, private conversations, follow-ups | ✅ Implemented (Phase 4) |
| Answer providers: offline extractive (default) and OpenAI-compatible LLM | ✅ Implemented (Phase 4). LLM tested against a mocked API only; answer quality with a real model not yet measured |
| RAG benchmark (retrieval hit@k, cited-answer accuracy, refusals) | ✅ Implemented (Phase 4); results in `docs/ai-design.md` |
| Streaming answers, cross-encoder reranking, query rewriting for follow-ups | ⏳ Possible improvements |
| AWS infrastructure as code (VPC, hardened EC2, KMS, Secrets Manager, least-privilege IAM, S3 backups, GitHub OIDC deploy role) | ✅ Implemented (Phase 10). Tested with mocked providers and Checkov; **not applied to a real AWS account** |
| Production stack: Caddy HTTPS, HSTS, strict CSP, read-only non-root containers, internal data network | ✅ Implemented (Phase 10), run in CI |
| Health-checked deploy with automatic rollback; nightly encrypted backups | ✅ Implemented (Phase 10). Rollback tested in CI; backups tested with a fake S3 only |
| Kubernetes manifests (restricted Pod Security, network policies, migrate job, PDB, HPA) | ✅ Implemented (Phase 10), deployed to kind in CI |
| Security scans: Trivy, OWASP ZAP baseline, Checkov, shellcheck | ✅ In CI (Phase 10) |
| Threat model (STRIDE) | ✅ `docs/threat-model.md` (Phase 10) |
| Email verification, password reset and change | ✅ Implemented (Phase 10 part 2) |
| MFA (TOTP + recovery codes, organization can require it) | ✅ Implemented (Phase 10 part 2) |
| SSO with OpenID Connect (PKCE, state, nonce, JWKS, auto-provisioning, SSO-only) | ✅ Implemented (Phase 10 part 2). Tested against the bundled mock IdP, not a real Okta/Entra tenant |
| Malware scanning of uploads (ClamAV, quarantine, fail closed) | ✅ Implemented (Phase 10 part 2). Tested with a fake clamd speaking the real protocol |
| Load tests (Locust) | ✅ Run (Phase 10 part 2), results in `docs/performance.md` |
| Domain events: versioned schemas, transactional outbox, Redis Streams consumer groups | ✅ Implemented (Phase 7) |
| Exactly-once effects, retries with backoff, dead letters with replay, crash recovery | ✅ Implemented (Phase 7) |
| Signed outbound webhooks (subscriptions per event type) and Events page | ✅ Implemented (Phase 7). Delivered to the mock receiver only |
| Traces across API, worker, events and connectors; trace IDs in responses and logs | ✅ Implemented (Phase 8) |
| Prometheus metrics (HTTP, RAG, LLM tokens and estimated cost, agents, connectors, ingestion, events), 12 alert rules, Grafana dashboard | ✅ Implemented (Phase 8); alert routing (Alertmanager) not configured |
| Observability page (per-organization AI and pipeline health) | ✅ Implemented (Phase 8) |
| Incident investigation: evidence from own records, cited timeline, hypotheses kept apart and required to cite evidence | ✅ Implemented (Phase 9). Tested with synthetic telemetry and a live run against the mock ServiceNow |
| Incident analyzers: offline correlation rules (default) and LLM with citation validation and rule fallback | ✅ Implemented (Phase 9). LLM analyzer tested against a mocked API only |
| Runbook retrieval and approval-gated remediation ticket | ✅ Implemented (Phase 9) |
| SAML, SCIM, passkeys | ⏳ Not planned (see `docs/account-security.md`) |

## 9. Feature verification matrix

Filled in only from real test runs and evidence. See `docs/testing.md`.

| Feature | Implemented | Tested | Evidence |
|---|---|---|---|
| Health checks + DB connectivity | Yes | Yes | `backend/tests/test_health.py` |
| Migrations apply cleanly | Yes | Yes | `backend/tests/test_migrations.py` |
| Frontend status page | Yes | Yes | `frontend/src/test/` |
| RAG pipeline (retrieval, citations, no-evidence, permissions) | Yes | Yes | `backend/tests/test_rag.py`, `test_answering.py`, `test_rag_eval.py`, `frontend/src/test/chat.test.tsx` |
| Agent orchestration with approvals | Yes | Yes | `backend/tests/test_agents.py`, `frontend/src/test/agents.test.tsx`, `scripts/smoke_test.py` |
| Authentication (JWT + refresh rotation) | Yes | Yes | `backend/tests/test_auth.py`, `frontend/src/test/auth.test.tsx` |
| RBAC / tenant isolation | Yes | Yes | `backend/tests/test_rbac_and_tenancy.py` |
| Audit logging | Yes | Yes | `backend/tests/test_rbac_and_tenancy.py`, `test_auth.py` |
| Reliable events (outbox, dedupe, retries, dead letters, replay, webhooks) | Yes | Yes (real PostgreSQL + Redis) | `backend/tests/test_events.py`, `frontend/src/test/events.test.tsx` |
| Enterprise connectors (mock systems) | Yes | Yes | `backend/tests/test_integrations.py`, `test_connectors.py`, `frontend/src/test/integrations.test.tsx`, `scripts/smoke_test.py` |
| Observability (traces across API/worker/connectors, metrics, alerts, AI cost) | Yes | Yes (tests + a live run with real Jaeger and Prometheus) | `backend/tests/test_observability.py`, `frontend/src/test/observability.test.tsx`, `infra/prometheus/alerts.test.yml`, `docs/observability.md` |
| Incident investigation | Yes | Yes (synthetic telemetry + a live run against the mock ServiceNow) | `backend/tests/test_incidents.py`, `frontend/src/test/incidents.test.tsx`, `docs/incidents-design.md` |
| Email verification, password reset and change | Yes | Yes | `backend/tests/test_account_security.py`, `frontend/src/test/security.test.tsx` |
| MFA (TOTP, recovery codes, organization requirement) | Yes | Yes (tests + a live browser run) | `backend/tests/test_account_security.py`, `frontend/src/test/security.test.tsx`, `docs/account-security.md` |
| SSO (OpenID Connect) | Yes | Yes (mock IdP in tests + a live browser run; no real Okta/Entra tenant) | `backend/tests/test_account_security.py`, `docs/account-security.md` |
| Malware scanning of uploads | Yes | Partly (fake clamd speaking the real protocol; not a real ClamAV) | `backend/tests/test_malware_scanning.py` |
| Load testing | Yes | Yes (Locust, 50 users, 2 vCPUs) | `loadtests/locustfile.py`, `docs/performance.md` |
| Docker deployment | Yes | Yes (CI builds all images, checks health, and runs an upload → worker → chunks smoke test) | `.github/workflows/ci.yml` (docker job), `scripts/smoke_test.py` |
| Production stack (HTTPS, headers, rollback) | Yes | Yes (CI: deploy.sh, smoke test over HTTPS, forced rollback, ZAP, Trivy; locally with Caddy + nginx) | `ci.yml` (production-stack job), `deploy/tests`, `docs/testing.md` |
| AWS infrastructure (Terraform) | Yes | Partly (mocked providers + Checkov; never applied) | `infra/terraform/aws/tests`, `ci.yml` (infra job) |
| Kubernetes | Yes | Yes (kind in CI: rollout, smoke test, network-policy enforcement, rollback) | `ci.yml` (kubernetes job), `deploy/k8s/tests` |
| Document ingestion pipeline | Yes | Yes | `backend/tests/test_documents.py`, `test_parsing_and_chunking.py`, `test_embeddings.py` |
| Worker reliability (retries, crash recovery, concurrency) | Yes | Yes | `backend/tests/test_ingestion_worker.py` |
| Rate limiting | Yes | Yes (real Redis) | `backend/tests/test_rate_limit.py` |
| Documents UI | Yes | Yes | `frontend/src/test/documents.test.tsx`, browser run in `docs/testing.md` |
