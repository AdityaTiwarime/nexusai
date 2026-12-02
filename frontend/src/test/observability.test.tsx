import { fireEvent, screen, waitFor, within } from "@testing-library/react";

import type { ObservabilitySummary } from "../api/client";
import { jsonResponse, mockApi, renderApp, signedInRoutes } from "./helpers";

const summary: ObservabilitySummary = {
  days: 7,
  since: "2026-11-26T00:00:00Z",
  tracing_enabled: true,
  chat: {
    questions: 40,
    answered: 34,
    no_evidence: 6,
    no_evidence_rate: 0.15,
    latency_p50_ms: 420,
    latency_p95_ms: 1830,
    input_tokens: 52_000,
    output_tokens: 6_400,
    estimated_cost_usd: 0.0116,
    by_model: [{ model: "gpt-4o-mini", answers: 34, input_tokens: 52_000, output_tokens: 6_400, estimated_cost_usd: 0.0116 }],
    daily: Array.from({ length: 7 }, (_, i) => ({ day: `2026-11-${26 + i}`, questions: i * 2, no_evidence: i % 2, tokens: i * 100 })),
  },
  agents: { runs_by_status: { completed: 9, awaiting_approval: 2, failed: 1 }, approvals_pending: 2, approval_wait_p50_minutes: 12.5 },
  connectors: [
    { kind: "servicenow", calls: 20, failures: 3, success_rate: 0.85, latency_p95_ms: 640, avg_attempts: 1.4 },
    { kind: "email", calls: 9, failures: 0, success_rate: 1, latency_p95_ms: 120, avg_attempts: 1 },
  ],
  pipeline: { documents_by_status: { ready: 12, failed: 1 }, jobs_failed: 1, jobs_retried: 2, event_dead_letters: 1, event_retrying: 0 },
};

describe("Observability page", () => {
  it("shows AI Chat health, cost, agents, connectors and processing", async () => {
    mockApi({ ...signedInRoutes("manager"), "GET /observability/summary": jsonResponse(summary) });
    renderApp("/observability");
    const chat = await screen.findByRole("region", { name: "AI Chat" });
    expect(within(chat).getByText("40")).toBeInTheDocument();
    expect(within(chat).getByText("15.0%")).toBeInTheDocument();
    expect(within(chat).getByText("420 ms / 1.8 s")).toBeInTheDocument();
    expect(within(chat).getAllByText("$0.01").length).toBeGreaterThan(0);
    expect(within(chat).getByRole("img", { name: "Questions per day" })).toBeInTheDocument();
    expect(within(chat).getByText("gpt-4o-mini")).toBeInTheDocument();

    const agents = screen.getByRole("region", { name: "Agents and approvals" });
    expect(within(agents).getByText(/awaiting approval/)).toBeInTheDocument();
    expect(within(agents).getByText("12.5 min")).toBeInTheDocument();

    const connectors = screen.getByRole("region", { name: "Connected systems" });
    const servicenow = within(connectors).getByText("servicenow").closest("tr")!;
    expect(within(servicenow).getByText("85.0%")).toHaveClass("text-rose-700"); // below 95%
    expect(within(servicenow).getByText("640 ms")).toBeInTheDocument();

    expect(screen.getByText("1 event dead letters")).toBeInTheDocument();
    expect(screen.getByText(/Tracing on/)).toBeInTheDocument();
  });

  it("changes the period", async () => {
    const spy = mockApi({ ...signedInRoutes("org_admin"), "GET /observability/summary": jsonResponse(summary) });
    renderApp("/observability");
    await screen.findByRole("region", { name: "AI Chat" });
    fireEvent.change(screen.getByLabelText("Period"), { target: { value: "30" } });
    await waitFor(() =>
      expect(spy.mock.calls.some(([url]) => String(url).includes("/observability/summary?days=30"))).toBe(true),
    );
  });

  it("explains an empty period and tracing being off", async () => {
    const empty: ObservabilitySummary = {
      ...summary,
      tracing_enabled: false,
      chat: { ...summary.chat, questions: 0, answered: 0, no_evidence: 0, no_evidence_rate: null, latency_p50_ms: null, latency_p95_ms: null, by_model: [] },
      connectors: [],
      agents: { runs_by_status: {}, approvals_pending: 0, approval_wait_p50_minutes: null },
      pipeline: { ...summary.pipeline, event_dead_letters: 0 },
    };
    mockApi({ ...signedInRoutes("org_admin"), "GET /observability/summary": jsonResponse(empty) });
    renderApp("/observability");
    expect(await screen.findByText("No questions in this period.")).toBeInTheDocument();
    expect(screen.getByText("No calls to connected systems in this period.")).toBeInTheDocument();
    expect(screen.getByText(/Tracing off/)).toBeInTheDocument();
  });

  it("is not available to employees", async () => {
    mockApi({ ...signedInRoutes("employee") });
    renderApp("/observability");
    await waitFor(() => expect(screen.queryByRole("heading", { name: "Observability" })).not.toBeInTheDocument());
    expect(screen.queryByRole("link", { name: "Observability" })).not.toBeInTheDocument();
  });
});
