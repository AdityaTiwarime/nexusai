# Performance and load testing (Phase 10)

`loadtests/locustfile.py` simulates signed-in people doing a realistic mix: list documents (4), search (3), ask AI Chat (2), load their profile (2), open the Observability page (1), with 1–3 s think time. It creates its own organization, 20 users and 4 documents before traffic starts. Raw results are in `loadtests/results/`.

## Setup

- One machine: **2 vCPU** (Intel Xeon 2.3 GHz), 8 GB RAM; PostgreSQL 16 + pgvector and Redis on the same machine.
- API: `uvicorn app.asgi:app --workers 2`; one background worker.
- Offline AI providers (hashing embeddings, extractive answers), so the numbers measure NexusAI itself, not an LLM provider. With a hosted model, AI Chat latency is dominated by the provider (see the `llm.chat` spans and `nexus_llm_request_duration_seconds`).
- Rate limits off (they would otherwise throttle 50 users sharing one IP).

## Results: 50 concurrent users, 2 minutes, 0 failures

**Logins spread out (2 new users per second), the realistic case:**

| Endpoint | Requests | Median | p95 | p99 |
|---|---|---|---|---|
| Documents list | 875 | 8 ms | 14 ms | 30 ms |
| Search (hybrid) | 673 | 8 ms | 15 ms | 37 ms |
| AI Chat answer | 415 | 12 ms | 20 ms | 35 ms |
| Profile (`/auth/me`) | 444 | 6 ms | 11 ms | 25 ms |
| Observability summary | 237 | 5 ms | 18 ms | 21 ms |
| Login (Argon2) | 50 | 180 ms | 230 ms | 230 ms |
| **All** | **2,694** (22.5 req/s) | **8 ms** | **18 ms** | **180 ms** |

**All 50 users signing in within 5 seconds (stress case):**

| | Before the fix | After the fix |
|---|---|---|
| Aggregate p95 / p99 | 25 ms / 1,700 ms | 23 ms / 1,400 ms |
| AI Chat p99 | 1,400 ms | 44 ms |
| Max | 2,910 ms | 2,290 ms |

## What the load test found and fixed

During a burst of sign-ins, *every* endpoint's tail latency jumped to 1–2 seconds, although their medians stayed under 15 ms. The cause: **Argon2 password hashing ran on the event loop**. Argon2 is slow on purpose (memory-hard, about 100 ms of CPU per hash on this machine), so each login froze all other requests in that worker. Password hashing and verification now run in a worker thread (`hash_password_async` / `verify_password_async`; argon2-cffi releases the GIL), and the AI Chat p99 during the burst dropped from 1.4 s to 44 ms.

The remaining tail in the stress case is real CPU saturation: 50 Argon2 hashes in 5 seconds on 2 cores. That's the intended cost of Argon2. More CPUs or more API replicas absorb it.

## Reproduce

```bash
pip install "locust==2.32.4"
NEXUS_RATE_LIMIT_ENABLED=false uvicorn app.asgi:app --workers 2 &
python -m app.worker &
locust -f loadtests/locustfile.py --host http://localhost:8000 --headless -u 50 -r 2 -t 2m --csv loadtests/results/steady
```

## Honest limits

- One small machine, offline AI providers, a small dataset (4 documents). Search and answer times grow with corpus size; pgvector's HNSW index keeps vector search sub-linear.
- Not run against the Kubernetes or production compose stack.
