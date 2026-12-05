# Interview pack

How to explain NexusAI: what it is, why it is built this way, what the numbers are, and what it doesn't do. Every number here comes from a test or a recorded run in [`testing.md`](testing.md).

## The 60-second version

NexusAI is a multi-tenant platform where a company's people ask questions over their own documents and get **answers with citations** (or an honest "the documents don't say"), and run **AI agent workflows** that create tickets in ServiceNow, look up customers in Salesforce and send emails, but **only after a manager approves the exact actions**. Around that sit the things a real deployment needs: reliable events and webhooks, tracing and metrics, AI-assisted incident investigation, SSO and MFA, and a tested deployment path with rollback. It's Python/FastAPI, PostgreSQL with pgvector, Redis, LangGraph and React, with 316 backend and 73 frontend tests in CI.

## Architecture in one breath

React SPA → FastAPI API (stateless, JWT access token in memory, refresh token in an httpOnly cookie) → PostgreSQL (data, pgvector embeddings, full-text index, outbox) and Redis (rate limits, event stream, SSO state). A separate worker process handles document ingestion and event delivery. Connectors call ServiceNow, Salesforce and an email API (mocked with synthetic data). Traces go to Jaeger, metrics to Prometheus/Grafana.

## The decisions worth talking about

| Decision | Why | Trade-off |
|---|---|---|
| **Hybrid retrieval** (pgvector + full-text, fused with Reciprocal Rank Fusion) | Vectors miss exact terms (policy numbers, names); keywords miss paraphrases. RRF combines ranks without tuning score scales. | Two queries per search; fine at this scale. |
| **Refuse when evidence is weak** | A wrong answer with a citation is worse than no answer. The model is never called if nothing relevant was retrieved, and invented citations are stripped. | Some answerable questions get "not enough evidence". |
| **Permissions in SQL**, not after retrieval | Filtering after top-k leaks counts and can return nothing; filtering in the query means restricted text never leaves the database. | Every query carries tenant and role filters. |
| **Agents can only call 4 typed tools** | No SQL, shell or free HTTP: the blast radius is defined by the tool list. Plans are validated as a whole. | Less flexible than a general agent; that's the point. |
| **Human approval with separation of duties** | The requester can never approve their own run; a conditional `UPDATE … WHERE status='pending'` makes double approval impossible. | Slower workflows for risky actions. |
| **Idempotency keys on every external create** | Retries after timeouts would otherwise create duplicate tickets. | The external system must support keys (the mocks do). |
| **Transactional outbox + Redis Streams** | Writing the event in the same transaction as the change means it's never lost or invented; consumer groups give redelivery; a consumption table makes effects exactly-once. | At-least-once delivery to webhooks (receivers de-duplicate by event ID). Kafka wasn't justified at this scale. |
| **Trace context stored with queued work** | The worker's spans join the original request's trace, so one trace shows upload → processing → webhook. | A column on jobs and events. |
| **Incident evidence and hypotheses kept apart** | An AI guess presented as fact is dangerous in an outage. Hypotheses must cite evidence IDs or they're dropped, LLM or rules. | The rule analyzer only knows its patterns. |
| **SSO: PKCE + server-side single-use state + nonce + pinned algorithms** | Each blocks a known OIDC attack (code interception, CSRF/login fixation, token replay, `alg=none`). Issuer allowlist blocks SSRF. | OIDC only, no SAML. |
| **Argon2 in a thread** | The load test showed hashing on the event loop froze everything during sign-in bursts. | A thread hop per login. |

## Numbers you can quote

- RAG benchmark (28 questions): **22/22 answerable questions answered with correct citations, 6/6 unanswerable refused**.
- Tests: **316 backend** (real PostgreSQL and Redis) + **73 frontend**, plus promtool rule tests, Terraform tests with mocked providers, Kubernetes on kind, Trivy, ZAP, Checkov in CI.
- Load test, 50 users on 2 vCPUs: **p95 18 ms** across the app, 0 failures; found and fixed the Argon2 event-loop bug (AI Chat p99 during a sign-in burst **1.4 s → 44 ms**).
- Tracing live run: the upload trace had **31 spans across API and worker**; the approval trace **46 spans** including the ServiceNow call.
- Incident live run: a wrong ServiceNow password caused real 401s; the investigation ranked "the credentials saved at 15:27 are probably wrong" first with high confidence, citing the change, the failures and the health check.

## Questions to expect, and the short answer

- **How do you stop hallucinations?** Retrieval first; no evidence, no model call; the prompt requires citations; citations that don't match a retrieved passage are removed; refusal is a first-class answer. Measured on the benchmark.
- **How is one tenant isolated from another?** Every table has `organization_id`; every query filters on the caller's org from the token, re-read from the database on each request; other tenants' objects return 404. Tested per module.
- **What happens if ServiceNow is down while an approved action runs?** Retries with backoff for 5xx/timeouts (not 4xx), the same idempotency key on every retry, the run is marked failed with the step error, and it can be retried later without duplicates.
- **What if Redis goes down?** Events wait in the outbox and are published later; rate limiting fails open with a warning; SSO sign-in reports "temporarily unavailable".
- **Why not let the LLM call APIs directly?** The plan is data, validated against a registry; mutating steps wait for approval; execution is deterministic code.
- **How would you scale it?** The API is stateless (more replicas behind the load balancer); workers scale by claiming jobs with `SKIP LOCKED`; read replicas for search; an HNSW index keeps vector search sub-linear; move events to Kafka only if throughput demands it.
- **What would you do next?** Invite links instead of admin-set passwords, SCIM deprovisioning, SAML, passkeys, applying the Terraform to a real AWS account, evaluation on a larger, domain-specific question set.

## Honest limits (say these before you're asked)

- All external systems are **mocks with synthetic data**; SSO was tested against a bundled mock identity provider; ClamAV against a fake daemon speaking the real protocol.
- The AWS Terraform is **tested with mocked providers and Checkov, never applied** to a real account.
- The RAG benchmark is small (28 questions) and offline providers were used for load tests.
