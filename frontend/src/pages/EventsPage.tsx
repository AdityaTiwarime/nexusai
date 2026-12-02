import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";

import { api, ApiError, type EventFailure, type WebhookSubscription } from "../api/client";
import { useAuth } from "../auth/AuthContext";
import { StatusBadge } from "../components/StatusBadge";
import { Button, ErrorAlert, Field, inputClass } from "../components/ui";

function errorText(err: unknown): string | null {
  if (!err) return null;
  return err instanceof ApiError ? err.detail : "Something went wrong";
}

function when(iso: string | null): string {
  return iso ? new Date(iso).toLocaleString() : "—";
}

function Card({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <section aria-label={label} className="rounded-xl border border-slate-200 bg-white p-5 shadow-sm">
      <h2 className="text-base font-semibold">{label}</h2>
      <div className="mt-3">{children}</div>
    </section>
  );
}

function Stat({ label, value, warn }: { label: string; value: string | number; warn?: boolean }) {
  return (
    <div className="rounded-lg bg-slate-50 p-3">
      <dt className="text-xs uppercase tracking-wide text-slate-500">{label}</dt>
      <dd className={`mt-1 text-xl font-semibold tabular-nums ${warn ? "text-rose-700" : "text-slate-900"}`}>{value}</dd>
    </div>
  );
}

function PipelineHealth() {
  const status = useQuery({ queryKey: ["event-status"], queryFn: api.eventStatus, refetchInterval: 10_000 });
  if (status.isError) return <ErrorAlert message={errorText(status.error)} />;
  const s = status.data;
  if (!s) return <p className="text-sm text-slate-500">Loading…</p>;
  const backlog = s.unpublished > 0 && (s.oldest_unpublished_seconds ?? 0) > 60;
  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center gap-2">
        {s.redis === "ok" ? (
          <StatusBadge tone="ok" label="Event bus connected" />
        ) : (
          <StatusBadge tone="error" label="Event bus unreachable (events wait safely in the outbox)" />
        )}
      </div>
      <dl className="grid gap-3 sm:grid-cols-4">
        <Stat label="Waiting to publish" value={s.unpublished} warn={backlog} />
        <Stat label="Retrying" value={s.retrying} />
        <Stat label="Dead letters" value={s.dead} warn={s.dead > 0} />
        <Stat label="Stream length" value={s.stream_length ?? "—"} />
      </dl>
      {s.groups.length > 0 && (
        <table className="w-full text-left text-xs">
          <thead className="text-slate-500">
            <tr>
              <th className="pb-1 pr-3 font-medium">Consumer group</th>
              <th className="pb-1 pr-3 text-right font-medium">In progress</th>
              <th className="pb-1 text-right font-medium">Not yet delivered</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-slate-100">
            {s.groups.map((g) => (
              <tr key={g.name}>
                <td className="py-1.5 pr-3 font-mono">{g.name}</td>
                <td className="py-1.5 pr-3 text-right tabular-nums">{g.pending}</td>
                <td className="py-1.5 text-right tabular-nums">{g.lag ?? "—"}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>
  );
}

function Failures() {
  const { hasRole } = useAuth();
  const isAdmin = hasRole("org_admin");
  const queryClient = useQueryClient();
  const failures = useQuery({ queryKey: ["event-failures"], queryFn: api.eventFailures });
  const replay = useMutation({
    mutationFn: (f: EventFailure) => api.replayEvent(f.consumer, f.event_id),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["event-failures"] });
      queryClient.invalidateQueries({ queryKey: ["event-status"] });
    },
  });
  if (failures.isError) return <ErrorAlert message={errorText(failures.error)} />;
  if (!failures.data || failures.data.length === 0)
    return <p className="text-sm text-slate-500">No failed deliveries. Every event reached its consumers.</p>;
  return (
    <div className="space-y-2">
      <div className="overflow-x-auto">
        <table className="w-full min-w-[640px] text-left text-xs">
          <thead className="text-slate-500">
            <tr>
              <th className="pb-1 pr-3 font-medium">Consumer</th>
              <th className="pb-1 pr-3 font-medium">Event</th>
              <th className="pb-1 pr-3 font-medium">State</th>
              <th className="pb-1 pr-3 text-right font-medium">Attempts</th>
              <th className="pb-1 pr-3 font-medium">Last error</th>
              <th className="pb-1 font-medium" />
            </tr>
          </thead>
          <tbody className="divide-y divide-slate-100">
            {failures.data.map((f) => (
              <tr key={`${f.consumer}-${f.event_id}`}>
                <td className="py-1.5 pr-3">{f.consumer_label}</td>
                <td className="py-1.5 pr-3 font-mono">{f.event_type}</td>
                <td className="py-1.5 pr-3">
                  {f.status === "dead" ? (
                    <StatusBadge tone="error" label="Dead letter" />
                  ) : (
                    <span className="text-slate-600">Retrying at {when(f.next_attempt_at)}</span>
                  )}
                </td>
                <td className="py-1.5 pr-3 text-right tabular-nums">{f.attempts}</td>
                <td className="py-1.5 pr-3 text-rose-700">{f.last_error ?? "—"}</td>
                <td className="py-1.5 text-right">
                  {isAdmin && f.status === "dead" && (
                    <Button variant="secondary" disabled={replay.isPending} onClick={() => replay.mutate(f)}>
                      Replay
                    </Button>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <ErrorAlert message={errorText(replay.error)} />
    </div>
  );
}

function SubscriptionForm({ types, onCreated }: { types: string[]; onCreated: (s: WebhookSubscription) => void }) {
  const queryClient = useQueryClient();
  const [name, setName] = useState("");
  const [url, setUrl] = useState("");
  const [selected, setSelected] = useState<string[]>([]);
  const create = useMutation({
    mutationFn: () => api.createSubscription({ name, url, event_types: selected }),
    onSuccess: (sub) => {
      setName("");
      setUrl("");
      setSelected([]);
      onCreated(sub);
      queryClient.invalidateQueries({ queryKey: ["event-subscriptions"] });
    },
  });
  const toggle = (t: string) => setSelected((cur) => (cur.includes(t) ? cur.filter((x) => x !== t) : [...cur, t]));
  return (
    <form
      className="mt-4 space-y-3 border-t border-slate-100 pt-4"
      onSubmit={(e) => {
        e.preventDefault();
        create.mutate();
      }}
    >
      <div className="grid gap-3 sm:grid-cols-2">
        <Field label="Subscription name">
          <input required className={inputClass} value={name} onChange={(e) => setName(e.target.value)} />
        </Field>
        <Field label="Endpoint URL" hint="Only hosts allowed by the administrator can be used.">
          <input
            required
            className={inputClass}
            placeholder="https://hooks.example.com/nexus"
            value={url}
            onChange={(e) => setUrl(e.target.value)}
          />
        </Field>
      </div>
      <fieldset>
        <legend className="text-sm font-medium text-slate-700">Events to send</legend>
        <div className="mt-2 flex flex-wrap gap-x-4 gap-y-2">
          {["*", ...types].map((t) => (
            <label key={t} className="flex items-center gap-1.5 text-sm text-slate-700">
              <input type="checkbox" checked={selected.includes(t)} onChange={() => toggle(t)} />
              <span className="font-mono text-xs">{t === "*" ? "All events" : t}</span>
            </label>
          ))}
        </div>
      </fieldset>
      <Button type="submit" disabled={create.isPending || selected.length === 0}>
        {create.isPending ? "Adding…" : "Add subscription"}
      </Button>
      <ErrorAlert message={errorText(create.error)} />
    </form>
  );
}

function Subscriptions({ types }: { types: string[] }) {
  const { hasRole } = useAuth();
  const isAdmin = hasRole("org_admin");
  const queryClient = useQueryClient();
  const [secret, setSecret] = useState<string | null>(null);
  const subs = useQuery({ queryKey: ["event-subscriptions"], queryFn: api.listSubscriptions });
  const refresh = () => queryClient.invalidateQueries({ queryKey: ["event-subscriptions"] });
  const toggle = useMutation({
    mutationFn: (s: WebhookSubscription) => api.updateSubscription(s.id, s.status === "active" ? "disabled" : "active"),
    onSuccess: refresh,
  });
  const remove = useMutation({ mutationFn: (s: WebhookSubscription) => api.deleteSubscription(s.id), onSuccess: refresh });

  return (
    <div className="space-y-3">
      {secret && (
        <div className="rounded-md bg-amber-50 p-3 text-sm text-amber-900 ring-1 ring-inset ring-amber-600/20">
          <p className="font-medium">Signing secret (shown once, copy it now):</p>
          <code className="mt-1 block break-all font-mono text-xs">{secret}</code>
          <p className="mt-1 text-xs">
            Each delivery carries an <code>X-NexusAI-Signature</code> header (HMAC over the timestamp and body) you can verify with this secret.
          </p>
        </div>
      )}
      {subs.data && subs.data.length === 0 && <p className="text-sm text-slate-500">No subscriptions yet.</p>}
      {subs.data?.map((s) => (
        <div key={s.id} className="flex flex-wrap items-start justify-between gap-3 rounded-lg border border-slate-200 p-3">
          <div className="min-w-0">
            <p className="text-sm font-medium text-slate-800">{s.name}</p>
            <p className="break-all font-mono text-xs text-slate-500">{s.url}</p>
            <p className="mt-1 text-xs text-slate-500">
              {s.event_types.map((t) => (t === "*" ? "All events" : t)).join(", ")} · last delivery{" "}
              {s.last_delivery_at ? `${when(s.last_delivery_at)} (${s.last_delivery_status})` : "never"}
            </p>
          </div>
          <div className="flex items-center gap-2">
            {s.status === "active" ? <StatusBadge tone="ok" label="Active" /> : <StatusBadge tone="pending" label="Disabled" />}
            {isAdmin && (
              <>
                <Button variant="secondary" onClick={() => toggle.mutate(s)}>
                  {s.status === "active" ? "Disable" : "Enable"}
                </Button>
                <Button variant="secondary" className="text-rose-700" onClick={() => remove.mutate(s)}>
                  Delete
                </Button>
              </>
            )}
          </div>
        </div>
      ))}
      <ErrorAlert message={errorText(toggle.error) ?? errorText(remove.error)} />
      {isAdmin && <SubscriptionForm types={types} onCreated={(sub) => setSecret(sub.secret ?? null)} />}
    </div>
  );
}

function EventLog({ types }: { types: string[] }) {
  const [type, setType] = useState("");
  const [open, setOpen] = useState<string | null>(null);
  const events = useQuery({ queryKey: ["events", type], queryFn: () => api.listEvents(type || undefined) });
  return (
    <div className="space-y-3">
      <label className="flex items-center gap-2 text-sm text-slate-700">
        Type
        <select className={`${inputClass} w-auto`} value={type} onChange={(e) => setType(e.target.value)}>
          <option value="">All types</option>
          {types.map((t) => (
            <option key={t} value={t}>
              {t}
            </option>
          ))}
        </select>
      </label>
      {events.isError && <ErrorAlert message={errorText(events.error)} />}
      {events.data && events.data.length === 0 && <p className="text-sm text-slate-500">No events yet.</p>}
      <ul className="divide-y divide-slate-100">
        {events.data?.map((e) => (
          <li key={e.id} className="py-2">
            <button
              type="button"
              className="flex w-full flex-wrap items-center justify-between gap-2 text-left"
              aria-expanded={open === e.id}
              onClick={() => setOpen(open === e.id ? null : e.id)}
            >
              <span className="font-mono text-xs text-slate-800">
                {e.type} <span className="text-slate-400">v{e.version}</span>
              </span>
              <span className="text-xs text-slate-500">
                {when(e.occurred_at)} · {e.published_at ? "published" : "waiting in outbox"}
              </span>
            </button>
            {open === e.id && (
              <pre className="mt-2 overflow-x-auto rounded-md bg-slate-50 p-2 text-xs text-slate-700">
                {JSON.stringify(e.payload, null, 2)}
              </pre>
            )}
          </li>
        ))}
      </ul>
    </div>
  );
}

export function EventsPage() {
  const types = useQuery({ queryKey: ["event-types"], queryFn: api.eventTypes });
  const typeNames = Object.keys(types.data ?? {}).sort();
  return (
    <div className="mx-auto max-w-5xl space-y-6">
      <header>
        <h1 className="text-2xl font-semibold tracking-tight">Events</h1>
        <p className="mt-1 text-sm text-slate-500">
          Every important change (documents processed, approvals, agent runs, tickets) is recorded as a versioned event
          in the same transaction, then delivered to consumers. Failed deliveries are retried with backoff and end up
          here as dead letters you can replay.
        </p>
      </header>
      <Card label="Pipeline health">
        <PipelineHealth />
      </Card>
      <Card label="Failed deliveries">
        <Failures />
      </Card>
      <Card label="Webhook subscriptions">
        <Subscriptions types={typeNames} />
      </Card>
      <Card label="Event log">
        <EventLog types={typeNames} />
      </Card>
    </div>
  );
}
