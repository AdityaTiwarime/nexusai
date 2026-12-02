import { fireEvent, screen, waitFor, within } from "@testing-library/react";

import type { DomainEvent, EventFailure, PipelineStatus, WebhookSubscription } from "../api/client";
import { jsonResponse, mockApi, renderApp, signedInRoutes } from "./helpers";

const types = { "document.processed": 1, "ticket.created": 1 };

const status: PipelineStatus = {
  unpublished: 0,
  oldest_unpublished_seconds: null,
  retrying: 1,
  dead: 1,
  redis: "ok",
  stream_length: 42,
  groups: [
    { name: "stats", pending: 0, lag: 0 },
    { name: "webhooks", pending: 1, lag: 2 },
  ],
};

const dead: EventFailure = {
  consumer: "webhook:s-1",
  consumer_label: "Webhook: Ops hook",
  event_id: "e-1",
  event_type: "ticket.created",
  status: "dead",
  attempts: 5,
  next_attempt_at: null,
  last_error: "returned HTTP 500",
  updated_at: "2026-12-02T10:00:00Z",
};

const sub: WebhookSubscription = {
  id: "s-1",
  name: "Ops hook",
  url: "https://hooks.example.com/nexus",
  event_types: ["ticket.created"],
  status: "active",
  last_delivery_at: "2026-12-02T10:00:00Z",
  last_delivery_status: "failed",
  created_at: "2026-12-01T10:00:00Z",
};

const event: DomainEvent = {
  id: "e-1",
  type: "ticket.created",
  version: 1,
  payload: { ticket_number: "TKT-0001", run_id: "r-1" },
  occurred_at: "2026-12-02T09:59:00Z",
  published_at: "2026-12-02T09:59:01Z",
};

function routes(role: "org_admin" | "manager" = "org_admin") {
  return {
    ...signedInRoutes(role),
    "GET /events/types": jsonResponse(types),
    "GET /events/status": jsonResponse(status),
    "GET /events/failures": jsonResponse([dead]),
    "GET /events/subscriptions": jsonResponse([sub]),
    "GET /events": jsonResponse([event]),
  };
}

describe("Events page", () => {
  it("shows pipeline health, dead letters, subscriptions and the event log", async () => {
    mockApi(routes());
    renderApp("/events");
    const health = await screen.findByRole("region", { name: "Pipeline health" });
    expect(await within(health).findByText("Event bus connected")).toBeInTheDocument();
    expect(within(health).getByText("webhooks")).toBeInTheDocument();
    const failures = screen.getByRole("region", { name: "Failed deliveries" });
    expect(await within(failures).findByText("returned HTTP 500")).toBeInTheDocument();
    expect(within(failures).getByText("Dead letter")).toBeInTheDocument();
    const subs = screen.getByRole("region", { name: "Webhook subscriptions" });
    expect(await within(subs).findByText("Ops hook")).toBeInTheDocument();
    const log = screen.getByRole("region", { name: "Event log" });
    fireEvent.click(await within(log).findByRole("button", { name: /ticket.created/ }));
    expect(within(log).getByText(/TKT-0001/)).toBeInTheDocument();
  });

  it("lets an admin replay a dead letter", async () => {
    let sent: unknown = null;
    mockApi({
      ...routes(),
      "POST /events/failures/replay": (init) => {
        sent = JSON.parse(String(init?.body));
        return jsonResponse({ status: "scheduled" }, 202);
      },
    });
    renderApp("/events");
    const failures = await screen.findByRole("region", { name: "Failed deliveries" });
    fireEvent.click(await within(failures).findByRole("button", { name: "Replay" }));
    await waitFor(() => expect(sent).toEqual({ consumer: "webhook:s-1", event_id: "e-1" }));
  });

  it("creates a subscription and shows its signing secret once", async () => {
    let sent: unknown = null;
    mockApi({
      ...routes(),
      "POST /events/subscriptions": (init) => {
        sent = JSON.parse(String(init?.body));
        return jsonResponse({ ...sub, id: "s-2", secret: "whsec-shown-once" }, 201);
      },
    });
    renderApp("/events");
    const subs = await screen.findByRole("region", { name: "Webhook subscriptions" });
    fireEvent.change(within(subs).getByLabelText("Subscription name"), { target: { value: "Ops hook" } });
    fireEvent.change(within(subs).getByLabelText(/Endpoint URL/), { target: { value: "https://hooks.example.com/nexus" } });
    fireEvent.click(await within(subs).findByLabelText("ticket.created"));
    fireEvent.click(within(subs).getByRole("button", { name: "Add subscription" }));
    expect(await screen.findByText("whsec-shown-once")).toBeInTheDocument();
    expect(sent).toEqual({ name: "Ops hook", url: "https://hooks.example.com/nexus", event_types: ["ticket.created"] });
  });

  it("managers can look but not replay or change subscriptions", async () => {
    mockApi(routes("manager"));
    renderApp("/events");
    const failures = await screen.findByRole("region", { name: "Failed deliveries" });
    expect(await within(failures).findByText("returned HTTP 500")).toBeInTheDocument();
    expect(within(failures).queryByRole("button", { name: "Replay" })).not.toBeInTheDocument();
    const subs = screen.getByRole("region", { name: "Webhook subscriptions" });
    expect(await within(subs).findByText("Ops hook")).toBeInTheDocument();
    expect(within(subs).queryByRole("button", { name: "Add subscription" })).not.toBeInTheDocument();
  });

  it("explains when the event bus is down", async () => {
    mockApi({ ...routes(), "GET /events/status": jsonResponse({ ...status, redis: "error", unpublished: 3 }) });
    renderApp("/events");
    expect(await screen.findByText(/Event bus unreachable/)).toBeInTheDocument();
  });
});
