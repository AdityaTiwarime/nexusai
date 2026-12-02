"""Hypotheses: possible explanations for the evidence, kept apart from it.

- RuleAnalyzer (default, offline): a fixed set of correlation rules. It only says what
  the rules know (credential failures, outages, rate limits, a change right before the
  failures, downstream agent failures, failing webhooks, document errors, chat quality).
- LLMAnalyzer: an OpenAI-compatible model reads the evidence summaries and proposes
  hypotheses as JSON.

Either way the output is untrusted. `validate` keeps a hypothesis only if it cites at
least one evidence ID that exists, and caps lengths and counts. A hypothesis that cites
nothing is an opinion, not an investigation result, so it is dropped.
"""

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field, ValidationError

from app.core.config import Settings
from app.llm.chat import ChatError, OpenAIChat
from app.modules.incidents.evidence import Evidence

CONFIDENCE_ORDER = {"high": 0, "medium": 1, "low": 2}
MAX_HYPOTHESES = 6


@dataclass
class Hypothesis:
    statement: str
    confidence: Literal["low", "medium", "high"]
    evidence_ids: list[str]
    next_checks: list[str] = field(default_factory=list)
    runbook_query: str = ""
    id: str = ""

    def to_json(self, generated_by: str) -> dict[str, Any]:
        return {
            "id": self.id,
            "statement": self.statement,
            "confidence": self.confidence,
            "evidence_ids": self.evidence_ids,
            "next_checks": self.next_checks,
            "runbook_query": self.runbook_query,
            "generated_by": generated_by,
        }


class Analyzer(Protocol):
    name: str

    async def analyze(self, title: str, evidence: list[Evidence]) -> list[Hypothesis]: ...


class _Proposed(BaseModel):
    statement: str = Field(min_length=10, max_length=500)
    confidence: Literal["low", "medium", "high"]
    evidence_ids: list[str] = Field(min_length=1, max_length=20)
    next_checks: list[str] = Field(default_factory=list, max_length=5)
    runbook_query: str = Field(default="", max_length=200)


def validate(raw: list[Any], evidence: list[Evidence]) -> list[Hypothesis]:
    """Keep only well-formed hypotheses that cite real evidence; number them H1, H2, ..."""
    known = {e.id for e in evidence}
    kept: list[Hypothesis] = []
    for item in raw:
        try:
            proposed = _Proposed.model_validate(item)
        except ValidationError:
            continue
        cited = [i for i in dict.fromkeys(proposed.evidence_ids) if i in known]
        if not cited:
            continue
        kept.append(
            Hypothesis(
                statement=proposed.statement.strip(),
                confidence=proposed.confidence,
                evidence_ids=cited,
                next_checks=[c.strip()[:300] for c in proposed.next_checks if c.strip()],
                runbook_query=proposed.runbook_query.strip() or proposed.statement[:200],
            )
        )
    # Stable sort: within a confidence level the producer's order (most specific first) stays.
    kept.sort(key=lambda h: CONFIDENCE_ORDER[h.confidence])
    kept = kept[:MAX_HYPOTHESES]
    for number, h in enumerate(kept, start=1):
        h.id = f"H{number}"
    return kept


# --- offline rules -----------------------------------------------------------------------

CHANGE_BEFORE_FAILURE = timedelta(hours=2)


def _when(at: datetime) -> str:
    return at.strftime("%H:%M UTC")


def _after(gap: timedelta) -> str:
    minutes = int(gap.total_seconds() // 60)
    return "right after" if minutes < 1 else f"{minutes} min later"


SECRET_CHANGES = {"integration.webhook_secret_rotated"}


def _touches_secrets(change: Evidence) -> bool:
    changed = change.attributes.get("changed") or []
    return change.attributes["action"] in SECRET_CHANGES or any(
        "secret" in c or "password" in c or "credential" in c for c in changed
    )


def _suspect_change(failures: Evidence, changes: list[Evidence]) -> Evidence | None:
    """The latest change to this system shortly before its first failure.

    A change is not suspected if a call succeeded after it (the system still worked).
    """
    a = failures.attributes
    last_success = a.get("last_success_before")
    candidates = [
        c
        for c in changes
        if c.attributes.get("target_id") == a["integration_id"]
        and timedelta(0) <= failures.first_at - c.first_at <= CHANGE_BEFORE_FAILURE
        and (last_success is None or c.first_at > datetime.fromisoformat(last_success))
    ]
    return max(candidates, key=lambda c: c.first_at, default=None)


class RuleAnalyzer:
    name = "rules"

    async def analyze(self, title: str, evidence: list[Evidence]) -> list[Hypothesis]:
        return validate([h.__dict__ for h in self._rules(evidence)], evidence)

    def _rules(self, evidence: list[Evidence]) -> list[Hypothesis]:
        by_kind: dict[str, list[Evidence]] = {}
        for e in evidence:
            by_kind.setdefault(e.kind, []).append(e)
        connector = by_kind.get("connector_failures", [])
        unhealthy = {
            e.attributes["integration_id"]: e for e in by_kind.get("connector_unhealthy", [])
        }
        changes = by_kind.get("config_change", [])
        out: list[Hypothesis] = []

        for e in connector:
            a = e.attributes
            name, kind = a["integration_name"], a["integration_kind"]
            classes: dict[str, int] = a["failure_classes"]
            share = {c: n / e.count for c, n in classes.items()}
            health = unhealthy.get(a["integration_id"])
            change = _suspect_change(e, changes)
            cited = [e.id] + ([health.id] if health else [])
            explained_change = False

            if share.get("auth", 0) >= 0.5:
                secret_change = change if change and _touches_secrets(change) else None
                strong = (e.count >= 3 and share["auth"] >= 0.8) or secret_change is not None
                statement = (
                    f"{name} rejected NexusAI's credentials (HTTP 401/403): the API token or "
                    "password was probably rotated, expired or revoked."
                )
                if secret_change:
                    statement = (
                        f"The credentials saved for {name} at {_when(secret_change.first_at)} "
                        f"are probably wrong: calls were rejected with HTTP 401/403 "
                        f"{_after(e.first_at - secret_change.first_at)}."
                    )
                    explained_change = True
                out.append(
                    Hypothesis(
                        statement=statement,
                        confidence="high" if strong else "medium",
                        evidence_ids=([secret_change.id] if secret_change else []) + cited,
                        next_checks=[
                            f"Run 'Test connection' for {name} on the Integrations page",
                            f"Ask the {kind} admin whether the integration user's "
                            "password or token changed",
                        ],
                        runbook_query=f"{kind} 401 unauthorized credentials password token expired",
                    )
                )
            if share.get("server", 0) + share.get("network", 0) >= 0.5:
                out.append(
                    Hypothesis(
                        statement=(
                            f"{name} was unavailable or degraded: calls failed with server "
                            "errors or timeouts even after retries."
                        ),
                        confidence="high" if health or e.count >= 5 else "medium",
                        evidence_ids=cited,
                        next_checks=[
                            f"Check the {kind} status page or ask its admins about an outage",
                            "Compare with the connector p95 latency on the Observability page",
                        ],
                        runbook_query=f"{kind} outage unavailable timeout",
                    )
                )
            if share.get("rate_limited", 0) >= 0.3:
                out.append(
                    Hypothesis(
                        statement=(
                            f"{name} rate-limited NexusAI (HTTP 429): "
                            "too many calls in a short time."
                        ),
                        confidence="medium",
                        evidence_ids=[e.id],
                        next_checks=[f"Check the API quota for the {kind} integration user"],
                        runbook_query=f"{kind} rate limit quota",
                    )
                )
            if change and not explained_change:
                out.append(
                    Hypothesis(
                        statement=(
                            f"The change to {name} at {_when(change.first_at)} "
                            f"({change.attributes['action']}) may have caused the failures "
                            f"that started {_after(e.first_at - change.first_at)}."
                        ),
                        confidence="medium",
                        evidence_ids=[change.id, e.id],
                        next_checks=[
                            "Open the audit log entry to see who changed what",
                            "Revert the change, then test the connection",
                        ],
                        runbook_query=f"{kind} integration configuration change rollback",
                    )
                )

        for e in by_kind.get("agent_failures", []):
            if connector:
                out.append(
                    Hypothesis(
                        statement=(
                            "The failed agent runs are a consequence of the connected-system "
                            "failures, not of planning: their actions could not "
                            "reach the external system."
                        ),
                        confidence="medium",
                        evidence_ids=[e.id] + [c.id for c in connector],
                        next_checks=[
                            "Retry the failed runs from the Workflows page "
                            "once the system works again"
                        ],
                        runbook_query="agent action failed external system retry",
                    )
                )
            else:
                out.append(
                    Hypothesis(
                        statement=(
                            "Agent runs failed for a reason inside NexusAI; "
                            "the step errors say which tool."
                        ),
                        confidence="low",
                        evidence_ids=[e.id],
                        next_checks=["Read the step errors on the failed runs"],
                        runbook_query="agent run failed",
                    )
                )

        for e in by_kind.get("event_delivery_failures", []):
            host = e.attributes.get("endpoint_host")
            if host:
                out.append(
                    Hypothesis(
                        statement=(
                            f"The webhook receiver at {host} is rejecting or not "
                            "answering deliveries; "
                            "events are piling up in retries or dead letters."
                        ),
                        confidence="high" if e.attributes["status"] == "dead" else "medium",
                        evidence_ids=[e.id],
                        next_checks=[
                            "Check the receiver's logs for requests with the "
                            "X-NexusAI-Event-ID header",
                            "Replay the dead letters from the Events page after it is fixed",
                        ],
                        runbook_query="webhook delivery failing receiver signature",
                    )
                )

        ingestion = by_kind.get("ingestion_failures", [])
        for e in ingestion:
            out.append(
                Hypothesis(
                    statement=(
                        "Some documents can't be processed (same error each time), so their "
                        "content is missing from search and AI Chat: "
                        f"{e.attributes['sample_error']}"
                    )[:500],
                    confidence="medium" if e.attributes["failed"] else "low",
                    evidence_ids=[e.id],
                    next_checks=[
                        "Open the documents and check their file type and contents",
                        "Reprocess after fixing",
                    ],
                    runbook_query="document upload processing failed parse",
                )
            )

        for e in by_kind.get("chat_no_evidence", []):
            out.append(
                Hypothesis(
                    statement=(
                        "People are asking about topics the organization's documents don't cover"
                        + (
                            ", or the documents that cover them failed to process."
                            if ingestion
                            else "."
                        )
                    ),
                    confidence="medium" if ingestion else "low",
                    evidence_ids=[e.id] + [i.id for i in ingestion],
                    next_checks=[
                        "Read the unanswered questions on the Observability page",
                        "Upload the missing documents",
                    ],
                    runbook_query="knowledge base missing documents",
                )
            )

        for e in by_kind.get("chat_latency", []):
            out.append(
                Hypothesis(
                    statement=(
                        "The AI model provider slowed down; answers waited on it longer than usual."
                    ),
                    confidence="low",
                    evidence_ids=[e.id],
                    next_checks=["Compare llm.chat span durations in Jaeger with retrieval spans"],
                    runbook_query="LLM provider slow latency",
                )
            )
        return out


# --- LLM analyzer --------------------------------------------------------------------------

ANALYZER_PROMPT = """You investigate incidents in a business application.
You get EVIDENCE: facts from the application's own records, each with an ID (E1, E2, ...).
Propose up to {max} hypotheses that could explain the incident.

Rules:
- Every hypothesis must cite the evidence IDs that support it in "evidence_ids".
- Never present a hypothesis as fact; say "probably" or "may" when unsure.
- Use only the evidence given. Do not invent systems, people, times or numbers.
- confidence is "high" only if several pieces of evidence point the same way.
- next_checks: concrete things a person can check to confirm or rule it out.
- runbook_query: a short search query to find the right runbook in the company's documents.

Answer with JSON only:
{{"hypotheses": [{{"statement": "...", "confidence": "low|medium|high",
"evidence_ids": ["E1"], "next_checks": ["..."], "runbook_query": "..."}}]}}"""


def evidence_for_prompt(evidence: list[Evidence]) -> str:
    """Summaries and attributes only: no row IDs, user IDs or message contents."""
    keep = {
        "integration_kind", "integration_name", "operations", "calls", "failures",
        "failure_classes", "http_statuses", "sample_error", "event_types", "status",
        "endpoint_host", "failed", "documents", "failed_tools", "sample_errors",
        "no_evidence_rate", "p95_ms", "baseline_p95_ms", "action", "target_type",
        "changed", "last_error", "current_state",
    }  # fmt: skip
    return json.dumps(
        [
            {
                "id": e.id,
                "kind": e.kind,
                "summary": e.summary,
                "first_at": e.first_at.isoformat(),
                "last_at": e.last_at.isoformat(),
                "count": e.count,
                "details": {k: v for k, v in e.attributes.items() if k in keep and v is not None},
            }
            for e in evidence
        ],
        default=str,
    )


class AnalysisError(Exception):
    pass


class LLMAnalyzer:
    def __init__(self, chat: OpenAIChat) -> None:
        self.chat = chat
        self.name = f"llm:{chat.model}"

    async def analyze(self, title: str, evidence: list[Evidence]) -> list[Hypothesis]:
        if not evidence:
            return []
        try:
            result = await self.chat.complete(
                [
                    {"role": "system", "content": ANALYZER_PROMPT.format(max=MAX_HYPOTHESES)},
                    {
                        "role": "user",
                        "content": (
                            f"INCIDENT: {title}\n\nEVIDENCE:\n" + evidence_for_prompt(evidence)
                        ),
                    },
                ],
                json_mode=True,
            )
            raw = json.loads(result.text)["hypotheses"]
            if not isinstance(raw, list):
                raise TypeError
        except ChatError as exc:
            raise AnalysisError(str(exc)) from exc
        except (ValueError, KeyError, TypeError) as exc:
            raise AnalysisError("The AI analyzer returned unreadable hypotheses.") from exc
        return validate(raw, evidence)

    async def aclose(self) -> None:
        await self.chat.aclose()


def build_analyzer(settings: Settings) -> Analyzer:
    if settings.incident_analyzer == "openai":
        assert settings.openai_api_key is not None  # enforced by Settings validation
        return LLMAnalyzer(
            OpenAIChat(
                api_key=settings.openai_api_key.get_secret_value(),
                model=settings.chat_model,
                base_url=settings.openai_base_url,
                timeout=settings.chat_timeout_seconds,
                max_output_tokens=settings.chat_max_output_tokens,
                purpose="incident",
            )
        )
    return RuleAnalyzer()
