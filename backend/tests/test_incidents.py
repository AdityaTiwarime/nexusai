"""Incident investigation: evidence from the organization's own records, a timeline that
cites it, hypotheses kept apart (and required to cite evidence), runbook passages from
documents, approval-gated remediation, tenant isolation and the LLM analyzer's guard rails.

Telemetry is synthetic: rows are written the way the connectors, worker and agents
write them, with timestamps inside the investigated window.
"""

import json
import uuid
from datetime import UTC, datetime, timedelta

import httpx
from sqlalchemy import select

from app.main import create_app
from app.modules.agents.models import AgentRun, Ticket
from app.modules.audit.models import AuditLog
from app.modules.documents.models import Document, DocumentVersion, IngestionJob
from app.modules.events.models import DomainEvent, EventConsumption, WebhookSubscription
from app.modules.incidents.analysis import LLMAnalyzer, RuleAnalyzer, validate
from app.modules.incidents.evidence import Evidence
from app.modules.integrations.models import Integration, IntegrationCall
from tests.conftest import API, add_user, bearer, drain, register_org, upload
from tests.test_answering import _chat, _reply

RUNBOOK = (
    b"Runbook: ServiceNow credentials expired. When ServiceNow returns 401 the integration "
    b"user's password or API token was rotated. Rotate the token in ServiceNow, update the "
    b"credentials on the Integrations page and run Test connection."
)


def ago(minutes: float) -> datetime:
    return datetime.now(UTC) - timedelta(minutes=minutes)


async def _team(client):
    admin = await register_org(client)
    manager = await add_user(client, admin, "manager@acme.com", "manager")
    return admin, manager


async def _servicenow(session, org: str, *, health: str = "unknown") -> Integration:
    integration = Integration(
        organization_id=uuid.UUID(org),
        kind="servicenow",
        name="Acme ServiceNow",
        base_url="http://localhost:9000",
        config={},
        secrets_encrypted="not-used-here",
        status="active",
        health_status=health,
        health_checked_at=ago(5) if health != "unknown" else None,
        last_error="HTTP 401 Unauthorized" if health == "error" else None,
    )
    session.add(integration)
    await session.flush()
    return integration


def _call(integration: Integration, minutes_ago: float, status: int | None, ok=False):
    return IntegrationCall(
        organization_id=integration.organization_id,
        integration_id=integration.id,
        operation="create_incident",
        outcome="success" if ok else "failure",
        http_status=status,
        attempts=1 if ok or status in (401, 403) else 3,
        latency_ms=120,
        error=None if ok else f"servicenow create_incident failed: HTTP {status}",
        created_at=ago(minutes_ago),
    )


async def _credentials_outage(
    sessions, admin, *, changed=("secrets",), status: int = 401, health: str = "error"
) -> None:
    """A change at -40 min, then ServiceNow fails (401 by default) and an agent run fails."""
    changed = list(changed)
    async with sessions() as session:
        integration = await _servicenow(session, admin.organization_id, health=health)
        session.add(
            AuditLog(
                organization_id=integration.organization_id,
                actor_id=uuid.UUID(admin.user_id),
                action="integration.updated",
                target_type="integration",
                target_id=str(integration.id),
                details={"changed": changed, "status": "active"},
                created_at=ago(40),
            )
        )
        session.add(_call(integration, 45, 201, ok=True))
        for minutes in (30, 25, 20, 10):
            session.add(_call(integration, minutes, status))
        session.add(
            AgentRun(
                organization_id=integration.organization_id,
                requested_by=uuid.UUID(admin.user_id),
                request="Create a ticket about the VPN outage",
                status="failed",
                planner="rules",
                steps=[
                    {
                        "index": 0,
                        "tool": "create_ticket",
                        "args": {},
                        "reason": "",
                        "mutating": True,
                        "status": "failed",
                        "error": "servicenow create_incident failed: HTTP 401",
                    }
                ],
                error="An action failed",
                created_at=ago(20),
                completed_at=ago(19),
            )
        )
        await session.commit()


async def _open(client, account, **body) -> httpx.Response:
    payload = {"title": "Tickets are not reaching ServiceNow", "severity": "high"} | body
    return await client.post(f"{API}/incidents", headers=bearer(account.token), json=payload)


# --- investigation -----------------------------------------------------------------------


async def test_investigation_separates_evidence_from_hypotheses(client, ingestor):
    admin, manager = await _team(client)
    await _credentials_outage(ingestor.sessions, admin)

    response = await _open(client, manager)
    assert response.status_code == 201, response.text
    incident = response.json()
    evidence = {e["id"]: e for e in incident["evidence"]}
    kinds = sorted(e["kind"] for e in evidence.values())
    assert kinds == ["agent_failures", "config_change", "connector_failures", "connector_unhealthy"]

    failures = next(e for e in evidence.values() if e["kind"] == "connector_failures")
    assert failures["count"] == 4
    assert failures["attributes"]["calls"] == 5
    assert failures["attributes"]["failure_classes"] == {"auth": 4}
    assert failures["attributes"]["http_statuses"] == [401]
    assert len(failures["refs"]) == 4 and failures["refs"][0]["type"] == "integration_call"

    # The timeline is in time order and every entry cites real evidence.
    times = [t["at"] for t in incident["timeline"]]
    assert times == sorted(times)
    assert {t["evidence_id"] for t in incident["timeline"]} <= set(evidence)
    assert incident["timeline"][0]["kind"] == "config_change"

    # Hypotheses are separate, attributed and cite evidence that exists.
    hypotheses = incident["hypotheses"]
    assert incident["analyzer"] == "rules"
    assert all(h["generated_by"] == "rules" for h in hypotheses)
    assert all(h["evidence_ids"] and set(h["evidence_ids"]) <= set(evidence) for h in hypotheses)
    top = hypotheses[0]
    change = next(e for e in evidence.values() if e["kind"] == "config_change")
    assert top["id"] == "H1" and top["confidence"] == "high"
    assert "credentials saved for Acme ServiceNow" in top["statement"]
    assert "rejected with HTTP 401/403 10 min later" in top["statement"]
    assert change["id"] in top["evidence_ids"] and failures["id"] in top["evidence_ids"]
    statements = " | ".join(h["statement"] for h in hypotheses)
    assert "consequence of the connected-system failures" in statements
    assert "may have caused" not in statements  # the change is already explained by H1
    assert not any(h["statement"] in [e["summary"] for e in evidence.values()] for h in hypotheses)

    async with ingestor.sessions() as session:
        event = await session.scalar(
            select(DomainEvent).where(DomainEvent.type == "incident.opened")
        )
        audit = await session.scalar(select(AuditLog).where(AuditLog.action == "incident.opened"))
    assert event.payload["evidence_count"] == 4 and event.payload["severity"] == "high"
    assert audit.details["hypotheses"] == len(hypotheses)


async def test_a_change_before_an_outage_is_suspected(client, ingestor):
    admin, manager = await _team(client)
    await _credentials_outage(
        ingestor.sessions, admin, changed=["base_url"], status=503, health="unknown"
    )
    incident = (await _open(client, manager)).json()
    statements = [h["statement"] for h in incident["hypotheses"]]
    assert any("unavailable or degraded" in s for s in statements)
    assert any(
        "change to Acme ServiceNow" in s and "(integration.updated)" in s and "10 min later" in s
        for s in statements
    )


async def test_a_change_followed_by_a_successful_call_is_not_suspected(client, ingestor):
    admin, manager = await _team(client)
    async with ingestor.sessions() as session:
        integration = await _servicenow(session, admin.organization_id)
        session.add(
            AuditLog(
                organization_id=integration.organization_id,
                action="integration.created",
                target_type="integration",
                target_id=str(integration.id),
                details={},
                created_at=ago(50),
            )
        )
        session.add(_call(integration, 45, 201, ok=True))  # it worked after the change
        session.add(_call(integration, 30, 503))
        await session.commit()
    incident = (await _open(client, manager)).json()
    assert not any("change to" in h["statement"] for h in incident["hypotheses"])


async def test_a_quiet_window_has_no_evidence_and_no_hypotheses(client):
    _, manager = await _team(client)
    incident = (await _open(client, manager, lookback_minutes=30)).json()
    assert incident["evidence"] == [] and incident["timeline"] == []
    assert incident["hypotheses"] == []  # nothing observed, so nothing is guessed


async def test_failures_outside_the_window_are_not_evidence(client, ingestor):
    admin, manager = await _team(client)
    await _credentials_outage(ingestor.sessions, admin)
    window = {
        "window_start": ago(240).isoformat(),
        "window_end": ago(180).isoformat(),
    }
    incident = (await _open(client, manager, **window)).json()
    # Only the current health state is reported; it is marked as such.
    assert [e["kind"] for e in incident["evidence"]] == ["connector_unhealthy"]
    assert incident["evidence"][0]["attributes"]["current_state"] is True


async def test_webhook_dead_letters_and_document_errors_become_evidence(client, ingestor):
    admin, manager = await _team(client)
    org = uuid.UUID(admin.organization_id)
    async with ingestor.sessions() as session:
        sub = WebhookSubscription(
            organization_id=org,
            name="Ops bridge",
            url="https://hooks.example.com/nexus",
            event_types=["*"],
            secret_encrypted="x",
        )
        session.add(sub)
        await session.flush()
        for _ in range(2):
            event = DomainEvent(
                id=uuid.uuid4(),
                organization_id=org,
                type="ticket.created",
                version=1,
                payload={},
                occurred_at=ago(30),
            )
            session.add(event)
            await session.flush()
            session.add(
                EventConsumption(
                    consumer=f"webhook:{sub.id}",
                    event_id=event.id,
                    organization_id=org,
                    status="dead",
                    attempts=5,
                    last_error="HTTP 410 Gone",
                    updated_at=ago(15),
                )
            )
        document = Document(organization_id=org, title="Scanned contract", file_type="pdf")
        session.add(document)
        await session.flush()
        version = DocumentVersion(
            document_id=document.id,
            organization_id=org,
            version=1,
            original_filename="contract.pdf",
            storage_key="k",
            size_bytes=10,
            sha256="0" * 64,
        )
        session.add(version)
        await session.flush()
        session.add(
            IngestionJob(
                document_id=document.id,
                version_id=version.id,
                organization_id=org,
                status="failed",
                attempts=3,
                last_error="No extractable text (scanned PDF?)",
                created_at=ago(25),
                finished_at=ago(24),
            )
        )
        await session.commit()

    incident = (await _open(client, manager, title="Webhooks and documents")).json()
    by_kind = {e["kind"]: e for e in incident["evidence"]}
    webhook = by_kind["event_delivery_failures"]
    assert webhook["count"] == 2
    assert webhook["attributes"]["endpoint_host"] == "hooks.example.com"
    assert webhook["attributes"]["event_types"] == ["ticket.created"]
    assert "Scanned contract" in by_kind["ingestion_failures"]["attributes"]["documents"]
    statements = [h["statement"] for h in incident["hypotheses"]]
    assert any("hooks.example.com" in s for s in statements)
    assert any("scanned PDF" in s for s in statements)


async def test_unanswered_questions_are_evidence(client):
    admin, manager = await _team(client)
    for question in ("What is the parking policy?", "Who runs payroll?", "Where is the VPN guide?"):
        response = await client.post(
            f"{API}/chat/ask", headers=bearer(admin.token), json={"question": question}
        )
        assert response.status_code == 200, response.text
    incident = (await _open(client, manager, title="Chat can't answer")).json()
    [evidence] = incident["evidence"]
    assert evidence["kind"] == "chat_no_evidence"
    assert evidence["attributes"]["no_evidence_rate"] == 1.0
    assert "don't cover" in incident["hypotheses"][0]["statement"]


async def test_runbooks_are_retrieved_from_the_organizations_documents(client, ingestor):
    admin, manager = await _team(client)
    await upload(client, admin, filename="servicenow-runbook.txt", data=RUNBOOK)
    await drain(ingestor)
    await _credentials_outage(ingestor.sessions, admin)

    incident = (await _open(client, manager)).json()
    assert incident["runbooks"], incident
    runbook = incident["runbooks"][0]
    assert runbook["document_title"] == "servicenow-runbook"
    assert "H1" in runbook["for_hypotheses"]
    assert "Rotate the token" in runbook["excerpt"]


async def test_window_is_validated(client):
    _, manager = await _team(client)
    future = (datetime.now(UTC) + timedelta(hours=2)).isoformat()
    assert (await _open(client, manager, window_end=future)).status_code == 422
    too_long = {"window_start": ago(60 * 24 * 10).isoformat(), "window_end": ago(1).isoformat()}
    response = await _open(client, manager, **too_long)
    assert response.status_code == 422 and "at most 168 hours" in response.json()["detail"]
    backwards = {"window_start": ago(5).isoformat(), "window_end": ago(10).isoformat()}
    assert (await _open(client, manager, **backwards)).status_code == 422


# --- access ------------------------------------------------------------------------------


async def test_incidents_are_for_managers_of_the_same_organization(client, ingestor):
    admin, manager = await _team(client)
    employee = await add_user(client, admin, "employee@acme.com", "employee")
    other = await register_org(client, "Globex", "admin@globex.com")
    await _credentials_outage(ingestor.sessions, other)  # another tenant's outage

    assert (await _open(client, employee)).status_code == 403
    incident = (await _open(client, manager)).json()
    assert incident["evidence"] == []  # Globex's failures are not visible to Acme

    url = f"{API}/incidents/{incident['id']}"
    assert (await client.get(url, headers=bearer(other.token))).status_code == 404
    assert (await client.get(url, headers=bearer(employee.token))).status_code == 403
    listed = (await client.get(f"{API}/incidents", headers=bearer(other.token))).json()
    assert listed == []


# --- remediation and resolution ------------------------------------------------------------


async def test_remediation_is_an_agent_run_that_waits_for_approval(client, ingestor):
    admin, manager = await _team(client)
    await _credentials_outage(ingestor.sessions, admin)
    incident = (await _open(client, manager)).json()
    url = f"{API}/incidents/{incident['id']}"

    response = await client.post(f"{url}/remediation", headers=bearer(manager.token), json={})
    assert response.status_code == 200, response.text
    remediation = response.json()["remediation"]
    assert remediation["status"] == "awaiting_approval"
    assert remediation["approval_status"] == "pending"
    async with ingestor.sessions() as session:
        assert await session.scalar(select(Ticket.id)) is None  # nothing happened yet
        run = await session.get(AgentRun, uuid.UUID(remediation["run_id"]))
    [step] = run.steps
    assert run.planner == "incident" and step["tool"] == "create_ticket"
    assert step["args"]["priority"] == "high"
    description = step["args"]["description"]
    assert "Observed evidence (from NexusAI records):" in description
    assert "Hypotheses (NOT confirmed, to investigate):" in description

    again = await client.post(f"{url}/remediation", headers=bearer(manager.token), json={})
    assert again.status_code == 409

    # Meanwhile an admin disables the broken connection, so the ticket is kept internally.
    async with ingestor.sessions() as session:
        integration = await session.scalar(select(Integration))
        integration.status = "disabled"
        await session.commit()

    approve = f"{API}/approvals/{remediation['approval_id']}/approve"
    assert (await client.post(approve, headers=bearer(manager.token), json={})).status_code == 403
    assert (await client.post(approve, headers=bearer(admin.token), json={})).status_code == 200

    done = (await client.get(url, headers=bearer(manager.token))).json()["remediation"]
    assert done["status"] == "completed" and done["approval_status"] == "approved"
    async with ingestor.sessions() as session:
        ticket = await session.scalar(select(Ticket))
    assert ticket.title == "Incident: Tickets are not reaching ServiceNow"


async def test_remediation_with_unknown_hypothesis_is_rejected(client):
    _, manager = await _team(client)
    incident = (await _open(client, manager)).json()
    response = await client.post(
        f"{API}/incidents/{incident['id']}/remediation",
        headers=bearer(manager.token),
        json={"hypothesis_ids": ["H9"]},
    )
    assert response.status_code == 422


async def test_resolving_closes_the_incident(client, ingestor):
    _, manager = await _team(client)
    incident = (await _open(client, manager)).json()
    url = f"{API}/incidents/{incident['id']}"
    response = await client.post(
        f"{url}/resolve", headers=bearer(manager.token), json={"resolution": "Token rotated"}
    )
    assert response.status_code == 200
    resolved = response.json()
    assert resolved["status"] == "resolved" and resolved["resolution"] == "Token rotated"
    assert resolved["resolved_by_email"] == "manager@acme.com"
    assert (
        await client.post(f"{url}/investigate", headers=bearer(manager.token))
    ).status_code == 409
    summary = (await client.get(f"{API}/incidents/summary", headers=bearer(manager.token))).json()
    assert summary == {"open": 0, "resolved": 1}
    async with ingestor.sessions() as session:
        assert await session.scalar(
            select(DomainEvent.id).where(DomainEvent.type == "incident.resolved")
        )


async def test_reinvestigating_picks_up_new_records(client, ingestor):
    admin, manager = await _team(client)
    incident = (await _open(client, manager, lookback_minutes=120)).json()
    assert incident["evidence"] == []
    await _credentials_outage(ingestor.sessions, admin)
    response = await client.post(
        f"{API}/incidents/{incident['id']}/investigate", headers=bearer(manager.token)
    )
    assert response.status_code == 200
    assert len(response.json()["evidence"]) == 4


# --- analyzers ---------------------------------------------------------------------------


def _evidence() -> list[Evidence]:
    at = ago(10)
    item = Evidence(
        kind="connector_failures",
        source="integration_calls",
        summary="4 failed calls to Acme ServiceNow",
        first_at=at,
        last_at=at,
        count=4,
        attributes={
            "integration_id": "x",
            "integration_kind": "servicenow",
            "integration_name": "Acme ServiceNow",
            "failure_classes": {"server": 4},
            "sample_error": "HTTP 503",
        },
    )
    item.id = "E1"
    return [item]


def test_hypotheses_without_real_evidence_are_dropped():
    kept = validate(
        [
            {
                "statement": "The database is out of disk space.",
                "confidence": "high",
                "evidence_ids": ["E9"],
            },
            {
                "statement": "Someone said so on Slack, trust me.",
                "confidence": "high",
                "evidence_ids": [],
            },
            {
                "statement": "ServiceNow had an outage.",
                "confidence": "medium",
                "evidence_ids": ["E1", "E1"],
            },
            {"statement": "short", "confidence": "low", "evidence_ids": ["E1"]},
            {
                "statement": "Certainly the cause, no doubt.",
                "confidence": "certain",
                "evidence_ids": ["E1"],
            },
        ],
        _evidence(),
    )
    assert [(h.id, h.statement, h.evidence_ids) for h in kept] == [
        ("H1", "ServiceNow had an outage.", ["E1"])
    ]


async def test_rule_analyzer_reports_an_outage():
    [h] = await RuleAnalyzer().analyze("x", _evidence())
    assert "unavailable or degraded" in h.statement and h.confidence == "medium"


async def test_llm_analyzer_only_sees_summaries_and_must_cite(client_factory, settings, ingestor):
    admin_holder = {}
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append(body["messages"][1]["content"])
        return _reply(
            json.dumps(
                {
                    "hypotheses": [
                        {
                            "statement": "The ServiceNow token was probably rotated.",
                            "confidence": "high",
                            "evidence_ids": ["E2", "E99"],
                            "next_checks": ["Test the connection"],
                            "runbook_query": "servicenow token",
                        },
                        {
                            "statement": "Aliens interfered with the network.",
                            "confidence": "low",
                            "evidence_ids": [],
                        },
                    ]
                }
            )
        )

    app = create_app(settings)
    async for client in client_factory(app):
        app.state.incident_analyzer = LLMAnalyzer(_chat(handler))
        admin, manager = await _team(client)
        admin_holder["admin"] = admin
        await _credentials_outage(ingestor.sessions, admin)
        incident = (await _open(client, manager)).json()

    assert incident["analyzer"] == "llm:gpt-test"
    [h] = incident["hypotheses"]
    assert h["evidence_ids"] == ["E2"] and h["generated_by"] == "llm:gpt-test"
    prompt = seen[0]
    assert "EVIDENCE" in prompt and "Acme ServiceNow" in prompt
    assert admin_holder["admin"].user_id not in prompt  # no user IDs sent to the model


async def test_unreadable_llm_output_falls_back_to_rules(client_factory, settings, ingestor):
    app = create_app(settings)
    async for client in client_factory(app):
        app.state.incident_analyzer = LLMAnalyzer(_chat(lambda r: _reply("not json at all")))
        admin, manager = await _team(client)
        await _credentials_outage(ingestor.sessions, admin)
        incident = (await _open(client, manager)).json()
    assert incident["analyzer"] == "rules (fallback: llm:gpt-test failed)"
    assert incident["hypotheses"] and incident["hypotheses"][0]["confidence"] == "high"
