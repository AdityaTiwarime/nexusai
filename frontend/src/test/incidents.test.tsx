import { fireEvent, screen, waitFor, within } from "@testing-library/react";

import type { Incident, IncidentBrief } from "../api/client";
import { jsonResponse, mockApi, renderApp, signedInRoutes } from "./helpers";

const incident: Incident = {
  id: "inc-1",
  title: "Tickets are not reaching ServiceNow",
  description: null,
  severity: "high",
  status: "open",
  window_start: "2026-12-02T10:00:00Z",
  window_end: "2026-12-02T11:00:00Z",
  analyzer: "rules",
  investigated_at: "2026-12-02T11:00:05Z",
  evidence: [
    {
      id: "E1",
      kind: "config_change",
      source: "audit_logs",
      summary: "integration.updated (credentials) on integration",
      first_at: "2026-12-02T10:20:00Z",
      last_at: "2026-12-02T10:20:00Z",
      count: 1,
      attributes: {},
      refs: [{ type: "audit_log", id: "a1" }],
    },
    {
      id: "E2",
      kind: "connector_failures",
      source: "integration_calls",
      summary: "4 failed calls to Acme ServiceNow (servicenow) create_incident out of 5; HTTP 401",
      first_at: "2026-12-02T10:30:00Z",
      last_at: "2026-12-02T10:50:00Z",
      count: 4,
      attributes: { sample_error: "servicenow create_incident failed: HTTP 401" },
      refs: [],
    },
  ],
  timeline: [
    { at: "2026-12-02T10:20:00Z", kind: "config_change", text: "integration.updated (credentials) on integration", evidence_id: "E1" },
    { at: "2026-12-02T10:30:00Z", kind: "connector_failures", text: "First of: 4 failed calls", evidence_id: "E2" },
  ],
  hypotheses: [
    {
      id: "H1",
      statement: "Acme ServiceNow rejected NexusAI's credentials (HTTP 401/403).",
      confidence: "high",
      evidence_ids: ["E2"],
      next_checks: ["Run 'Test connection' for Acme ServiceNow on the Integrations page"],
      runbook_query: "servicenow credentials",
      generated_by: "rules",
    },
    {
      id: "H2",
      statement: "The change to Acme ServiceNow at 10:20 UTC may have caused the failures.",
      confidence: "medium",
      evidence_ids: ["E1", "E2"],
      next_checks: [],
      runbook_query: "servicenow change",
      generated_by: "rules",
    },
  ],
  runbooks: [
    {
      document_id: "doc-1",
      document_title: "servicenow-runbook",
      chunk_index: 0,
      page_start: null,
      excerpt: "Rotate the token in ServiceNow and run Test connection.",
      score: 0.82,
      for_hypotheses: ["H1"],
    },
  ],
  remediation: null,
  opened_by_email: "manager@acme.com",
  resolved_by_email: null,
  resolved_at: null,
  resolution: null,
  created_at: "2026-12-02T11:00:05Z",
};

const brief: IncidentBrief = {
  id: "inc-1",
  title: incident.title,
  severity: "high",
  status: "open",
  window_start: incident.window_start,
  window_end: incident.window_end,
  evidence_count: 2,
  hypothesis_count: 2,
  top_hypothesis: incident.hypotheses[0].statement,
  created_at: incident.created_at,
  resolved_at: null,
};

describe("Incidents", () => {
  it("lists incidents and opens a new investigation", async () => {
    const spy = mockApi({
      ...signedInRoutes("manager"),
      "GET /incidents": jsonResponse([brief]),
      "POST /incidents": jsonResponse(incident, 201),
      "GET /incidents/inc-1": jsonResponse(incident),
    });
    renderApp("/incidents");
    const list = await screen.findByRole("region", { name: "Incident list" });
    expect(await within(list).findByText(/Top hypothesis: Acme ServiceNow rejected/)).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText("What is going wrong?"), { target: { value: "Tickets are not reaching ServiceNow" } });
    fireEvent.change(screen.getByLabelText("Severity"), { target: { value: "high" } });
    fireEvent.change(screen.getByLabelText("Look at"), { target: { value: "240" } });
    fireEvent.click(screen.getByRole("button", { name: "Open and investigate" }));

    expect(await screen.findByRole("heading", { name: incident.title })).toBeInTheDocument();
    const [, init] = spy.mock.calls.find(([url, i]) => String(url).endsWith("/incidents") && i?.method === "POST")!;
    expect(JSON.parse(String(init!.body))).toEqual({
      title: "Tickets are not reaching ServiceNow",
      severity: "high",
      lookback_minutes: 240,
    });
  });

  it("shows evidence, timeline and hypotheses separately, with citations", async () => {
    mockApi({ ...signedInRoutes("manager"), "GET /incidents/inc-1": jsonResponse(incident) });
    renderApp("/incidents/inc-1");
    const evidence = await screen.findByRole("region", { name: "Evidence" });
    expect(within(evidence).getByText(/4 failed calls to Acme ServiceNow/)).toBeInTheDocument();
    expect(within(evidence).getByText("servicenow create_incident failed: HTTP 401")).toBeInTheDocument();

    const timeline = screen.getByRole("region", { name: "Timeline" });
    expect(within(timeline).getAllByRole("listitem")).toHaveLength(2);

    const hypotheses = screen.getByRole("region", { name: "Hypotheses" });
    expect(within(hypotheses).getByText(/Possible explanations, not facts/)).toBeInTheDocument();
    expect(within(hypotheses).getByText("high confidence")).toBeInTheDocument();
    // Each hypothesis links to the evidence it cites.
    const h2 = within(hypotheses).getByText(/may have caused the failures/).closest("li")!;
    expect(within(h2).getByRole("link", { name: "E1" })).toHaveAttribute("href", "#evidence-E1");

    const runbooks = screen.getByRole("region", { name: "Runbooks" });
    expect(within(runbooks).getByRole("link", { name: "servicenow-runbook" })).toHaveAttribute("href", "/documents/doc-1");
    expect(within(runbooks).getByText("for H1")).toBeInTheDocument();
  });

  it("proposes a remediation ticket with the chosen hypotheses, then shows it waiting for approval", async () => {
    const waiting: Incident = {
      ...incident,
      remediation: { run_id: "run-1", status: "awaiting_approval", approval_id: "ap-1", approval_status: "pending", summary: null },
    };
    const spy = mockApi({
      ...signedInRoutes("manager"),
      "GET /incidents/inc-1": jsonResponse(incident),
      "POST /incidents/inc-1/remediation": jsonResponse(waiting),
    });
    renderApp("/incidents/inc-1");
    fireEvent.click(await screen.findByLabelText("Include H1 in the remediation ticket"));
    fireEvent.click(screen.getByRole("button", { name: "Propose remediation ticket" }));
    expect(await screen.findByText("Ticket waiting for approval")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Propose remediation ticket" })).not.toBeInTheDocument();
    const [, init] = spy.mock.calls.find(([url]) => String(url).includes("/remediation"))!;
    expect(JSON.parse(String(init!.body))).toEqual({ hypothesis_ids: ["H1"] });
  });

  it("resolves an incident", async () => {
    const resolved: Incident = {
      ...incident,
      status: "resolved",
      resolution: "Rotated the ServiceNow token",
      resolved_by_email: "manager@acme.com",
      resolved_at: "2026-12-02T12:00:00Z",
    };
    mockApi({
      ...signedInRoutes("manager"),
      "GET /incidents/inc-1": jsonResponse(incident),
      "POST /incidents/inc-1/resolve": jsonResponse(resolved),
    });
    renderApp("/incidents/inc-1");
    fireEvent.change(await screen.findByLabelText("What fixed it?"), { target: { value: "Rotated the ServiceNow token" } });
    fireEvent.click(screen.getByRole("button", { name: "Mark resolved" }));
    await waitFor(() => expect(screen.queryByRole("button", { name: "Mark resolved" })).not.toBeInTheDocument());
    const resolution = screen.getByRole("region", { name: "Resolution" });
    expect(within(resolution).getByText("Rotated the ServiceNow token")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Investigate again" })).not.toBeInTheDocument();
  });

  it("is not available to employees", async () => {
    mockApi({ ...signedInRoutes("employee") });
    renderApp("/incidents");
    await waitFor(() => expect(screen.queryByRole("heading", { name: "Incidents" })).not.toBeInTheDocument());
    expect(screen.queryByRole("link", { name: "Incidents" })).not.toBeInTheDocument();
  });
});
