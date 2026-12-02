# NexusAI Architecture

## High-level view

```mermaid
flowchart TB
    subgraph Client
        UI[React + TypeScript SPA<br/>Vite · Tailwind · TanStack Query]
    end

    subgraph API["FastAPI application (modular monolith)"]
        GW[HTTP layer<br/>CORS · request IDs · rate limits]
        AUTH[Auth · RBAC · tenant isolation]
        RAG[Retrieval & RAG engine]
        AGENT[Agent engine<br/>LangGraph state machine]
        INT[Integration service<br/>connector framework]
        WF[Workflow & approval service]
        AUD[Audit & analytics]
        INC[Incident investigation]
    end

    subgraph Workers["Background worker (same codebase)"]
        ING[Document ingestion<br/>parse · chunk · embed]
        RUN[Long-running agent runs]
    end

    subgraph Data
        PG[(PostgreSQL + pgvector)]
        REDIS[(Redis<br/>rate limits · cache)]
        KAFKA[(Redis Streams<br/>domain events, fed by the outbox)]
    end

    subgraph External
        LLM[LLM providers<br/>via common interface]
        CRM[Salesforce / ServiceNow / Graph<br/>mock connectors first]
    end

    subgraph Observability
        OTEL[Jaeger<br/>OTLP traces]
        PROM[Prometheus]
        GRAF[Grafana]
    end

    UI -->|REST / JSON| GW
    GW --> AUTH
    AUTH --> RAG & AGENT & INT & WF & AUD & INC
    RAG --> PG
    RAG --> LLM
    AGENT --> RAG
    AGENT --> WF
    AGENT --> INT
    INT --> CRM
    WF --> PG
    AUD --> PG
    API --> REDIS
    API -->|jobs table| PG
    PG -->|SKIP LOCKED claim| Workers
    Workers --> PG
    Workers --> LLM
    API -. events .-> KAFKA
    KAFKA -. events .-> Workers
    API -. traces .-> OTEL
    Workers -. traces .-> OTEL
    PROM -. scrapes /metrics .-> API
    PROM -. scrapes :9101 .-> Workers
    GRAF --> PROM
    GRAF --> OTEL
```

## Component responsibilities

| Component | Responsibility | Phase |
|---|---|---|
| Frontend | Dashboard, chat workspace, documents, approvals, admin, observability pages | 1 → 10 |
| HTTP layer | Routing, CORS, request/correlation IDs, error envelope, rate limiting | 1 (IDs), 3 (rate limits) |
| Auth / RBAC / tenancy | Users, orgs, roles, JWT access + refresh tokens, tenant-scoped queries | 2 |
| Document intelligence | Upload validation, text + metadata extraction, chunking, embeddings, versioning, dedupe | 3 |
| RAG engine | Query preprocessing, hybrid retrieval, permission filtering, reranking, cited answers, "insufficient evidence" responses | 4 |
| Agent engine | LangGraph state machine: intent → plan → tool selection → approval gate → execution → validation | 5 |
| Workflow & approvals | Pending / approved / rejected / expired approvals, ownership, history | 5 |
| Integration service | Connector interface, OAuth2/token storage, health checks, retries, rate-limit handling, webhooks | 6 |
| Event layer | Event schemas, validation, idempotent consumers, retries, dead-letter queue | 7 |
| Audit & analytics | Append-only audit log of security-relevant and AI actions | 2+ |
| Observability | OTel traces and metrics (app, AI, infra), Grafana dashboards | 8 |
| Incident investigation | Gathers evidence from NexusAI's own records (connector calls, health checks, deliveries, jobs, agent runs, chat answers, audit log), builds a cited timeline, keeps hypotheses apart (each must cite evidence), retrieves runbooks, proposes an approval-gated ticket | 9 ✅ |

## Document ingestion flow (Phase 3)

```mermaid
sequenceDiagram
    participant B as Browser
    participant A as FastAPI
    participant S as File storage (volume)
    participant D as PostgreSQL
    participant W as Worker
    participant E as Embedding provider

    B->>A: POST /documents (multipart)
    A->>A: validate type, content, size; sha256 duplicate check
    A->>S: write original file
    A->>D: INSERT document, version, job, audit event (one transaction)
    A-->>B: 201 {status: queued}
    loop every second
        W->>D: claim next job (FOR UPDATE SKIP LOCKED)
    end
    W->>S: read file
    W->>W: parse → chunk
    W->>E: embed chunks (batched)
    W->>D: replace chunks + mark ready (one transaction)
    B->>A: GET /documents/{id} (polls while queued/processing)
    A-->>B: {status: ready, chunk_count}
```

Details: [`ai-design.md`](ai-design.md) (pipeline) and [`operations.md`](operations.md) (running the worker).

## Integrations (Phase 6)

Agent tools reach external systems only through per-organization connectors (allowlisted hosts, timeouts, retries with backoff, idempotency keys, call log). ServiceNow reports changes back through signed webhooks. In this repository the external systems are a mock service container. Details: [`integrations-design.md`](integrations-design.md).

## Agent approval flow (Phase 5)

```mermaid
sequenceDiagram
    participant E as Employee
    participant A as FastAPI
    participant G as LangGraph (plan / execute)
    participant D as PostgreSQL
    participant M as Manager

    E->>A: POST /agents/runs {request}
    A->>G: plan graph: plan, validate, run read-only steps
    G-->>A: steps (create/send steps awaiting approval)
    A->>D: agent_run + approval_request (exact actions) + audit
    M->>A: POST /approvals/{id}/approve
    A->>D: UPDATE ... WHERE status='pending' (one winner), commit
    A->>G: execute graph: each action in a savepoint, then verify
    G->>D: ticket + outbox message (unique per run and step)
    A->>D: run completed + audit
    A-->>M: result with ticket number
```

Details: [`agents-design.md`](agents-design.md).

## Question answering flow (Phase 4)

```mermaid
sequenceDiagram
    participant B as Browser
    participant A as FastAPI
    participant D as PostgreSQL
    participant L as Answer provider

    B->>A: POST /chat/ask {question, conversation_id?}
    A->>A: per-user rate limit (Redis)
    A->>A: embed the question
    A->>D: vector search + keyword search<br/>(org, role and status filters inside SQL)
    A->>A: fuse (RRF), evidence filter, rerank
    alt no evidence
        A->>A: "I couldn't find this", no model call
    else evidence
        A->>L: numbered sources + question (+ history)
        L-->>A: answer with [n] citations
        A->>A: drop invalid citations; no valid citation = no evidence
    end
    A->>D: save question + answer (citations, model, tokens, latency)
    A-->>B: answer with clickable citations
```

## Request flow (Phase 1)

```mermaid
sequenceDiagram
    participant B as Browser (React)
    participant N as nginx (frontend container)
    participant A as FastAPI
    participant D as PostgreSQL

    B->>N: GET /api/v1/health/ready
    N->>A: proxy /api/* (keeps same origin)
    A->>A: assign X-Request-ID, start timer
    A->>D: SELECT 1 (with timeout)
    D-->>A: ok
    A-->>N: 200 {status: ok, checks: {database: ok}}
    N-->>B: 200 + X-Request-ID header
```

## Key design decisions

1. **Modular monolith first.** One FastAPI app with clear module boundaries is faster to build, test and deploy than ten microservices, and it is what most real enterprise AI products start as. The worker is a separate *process* from the same codebase so slow work never blocks API requests.
2. **Async SQLAlchemy 2.0 + asyncpg.** The API spends most of its time waiting on the database and LLM providers; async I/O keeps one process responsive under concurrent requests.
3. **Liveness vs readiness.** `/health/live` never touches dependencies (is the process up?). `/health/ready` checks PostgreSQL with a timeout (can it serve traffic?). Orchestrators like ECS/Kubernetes use these differently: a failing readiness check stops traffic, a failing liveness check restarts the container.
4. **Request IDs from day one.** Every response carries `X-Request-ID`, and every log line includes it. Phase 8 links the same ID to OpenTelemetry trace IDs, so a request can be followed across the API, RAG pipeline, agents and connectors.
5. **Configuration through environment variables** (pydantic-settings), validated at startup. Secrets never live in the repo; `.env.example` documents every variable.
6. **Same-origin API in Docker.** nginx serves the built frontend and proxies `/api` to the backend, so the browser never needs CORS in the containerised setup. CORS is still configured for the Vite dev server.
7. **Provider-agnostic AI layer.** Application code depends on an interface, not on one vendor's SDK; a deterministic offline provider keeps tests and demos runnable without API keys. Embeddings use it since Phase 3; chat models join in Phase 4.
8. **PostgreSQL as the job queue, Redis for rate limits only (Phase 3).** Jobs are written in the same transaction as the upload, so work can't be lost or orphaned, and a Redis outage never stops ingestion or logins (the rate limiter fails open).
9. **Infrastructure that can be verified without a cloud account (Phase 10).** Terraform is tested with mocked AWS providers, the production stack and the Kubernetes manifests run in CI (Docker and kind), and every security rule that matters (no SSH, IMDSv2 hop limit 1, no secrets in user data, least-privilege roles, enforced network policies) is an automated assertion rather than a sentence in a document.

## Deployment view (Phase 10)

| Target | Shape |
|---|---|
| Single AWS server | Caddy (HTTPS) → nginx frontend → API / worker → PostgreSQL / Redis on an internal network, all in Docker Compose on one EC2 instance with a separate encrypted data volume. Secrets from Secrets Manager, backups to S3, deploys through SSM from GitHub Actions (OIDC). |
| Kubernetes | Same containers as Deployments, a migration Job, restricted Pod Security, default-deny network policies. In-cluster data stores for kind; RDS/ElastiCache/EFS assumed for production. |

Diagrams, steps and limits: [`deployment.md`](deployment.md). Threats and mitigations: [`threat-model.md`](threat-model.md).
