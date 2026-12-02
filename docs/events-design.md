# Events design (Phase 7)

Important changes in NexusAI are recorded as **versioned domain events** and delivered to consumers reliably: a crash, a Redis outage or a failing receiver never loses an event or applies its effect twice.

## Flow

```mermaid
flowchart LR
    A[API / worker change] -->|same transaction| O[(events table<br/>outbox)]
    O -->|relay| S[[Redis stream<br/>nexusai:events]]
    S -->|consumer group: stats| ST[Daily activity counts]
    S -->|consumer group: webhooks| WH[Signed outbound webhooks]
    ST & WH -->|record handled| C[(event_consumptions)]
    C -->|failure| R[Retry with backoff]
    R -->|after max attempts| D[Dead letter]
    D -->|admin replay| R
```

## Event types

Payloads are validated against a strict schema (unknown fields rejected) when the event is recorded, so consumers never see an event that breaks its contract. An incompatible change means a new version.

| Type | Version | Emitted when |
|---|---|---|
| `document.processed` | 1 | The worker finishes a document (ready or failed) |
| `approval.requested` | 1 | An agent run waits for a manager |
| `approval.decided` | 1 | A manager approves or rejects |
| `agent_run.finished` | 1 | A run completes, fails or is rejected |
| `ticket.created` | 1 | An approved action creates a ticket |
| `ticket.status_changed` | 1 | A signed ServiceNow webhook updates a ticket |
| `incident.opened` | 1 | A manager opens an incident (Phase 9) |
| `incident.resolved` | 1 | An incident is resolved (Phase 9) |

## Guarantees and how they are achieved

| Problem | Solution |
|---|---|
| Change saved but event lost (or the reverse) | **Transactional outbox**: the event row is written in the same database transaction as the change |
| Redis down | Events wait in the outbox (`published_at` is null) and are published when Redis is back |
| Consumer crashes mid-message | Redis consumer groups; unacknowledged messages are **reclaimed** after `event_claim_idle_seconds` |
| Duplicate delivery (relay or Redis redelivers) | `event_consumptions` has one row per (consumer, event), written in the same transaction as the consumer's effect, so a second delivery is a no-op |
| Receiver failing | Retries with exponential backoff (`event_retry_base_seconds`: 10 s, 20 s, 40 s, …), then **dead letter** after `event_max_attempts` (5) |
| Fixing a dead letter | Org admins **replay** it from the Events page or `POST /events/failures/replay`; audited |
| Outbound webhooks | HMAC-signed (`X-NexusAI-Signature` over timestamp + body), event ID header for receiver de-duplication, URL host allowlist (same SSRF rules as connectors), secret encrypted at rest and shown once |

Delivery is **at-least-once** at every hop. Internal effects are made **exactly-once** by `event_consumptions`. Outbound webhooks can't share a transaction with the receiver, so they are at-least-once and carry the event ID.

## Why Redis Streams and not Kafka

The roadmap allowed Kafka "where justified". At this scale (one API, one worker, thousands of events a day) Kafka would add a cluster to run and secure for no gain. Redis is already part of the stack, and streams with consumer groups provide what's needed: ordered log, multiple independent consumers, acknowledgements and redelivery. The outbox and consumption table keep the design broker-independent, so moving to Kafka later changes the relay and consumer loop only.

## Tables

| Table | Purpose |
|---|---|
| `events` | Outbox and event log: type, version, payload JSONB, organization, `occurred_at`, `published_at` |
| `event_consumptions` | One row per (consumer, event): status (`done`, `retrying`, `dead`), attempts, next attempt, last error |
| `event_daily_counts` | Per-organization daily counts by type (the `stats` consumer) |
| `webhook_subscriptions` | Endpoint URL, event types (or `*`), encrypted signing secret, status, last delivery |

## Access

Managers and org admins can view the event log, pipeline health and failures. Only org admins can replay dead letters and manage subscriptions. Everything is scoped to the caller's organization.

## Evidence

`backend/tests/test_events.py` (15 tests, real PostgreSQL and Redis) and `frontend/src/test/events.test.tsx` (5 tests). See [`testing.md`](testing.md).
