import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";

import {
  api,
  ApiError,
  type Incident,
  type IncidentEvidence,
  type IncidentHypothesis,
  type Severity,
} from "../api/client";
import { StatusBadge } from "../components/StatusBadge";
import { Button, ErrorAlert, Field, inputClass } from "../components/ui";

function errorText(err: unknown): string | null {
  if (!err) return null;
  return err instanceof ApiError ? err.detail : "Something went wrong";
}

const time = new Intl.DateTimeFormat("en-GB", { dateStyle: "medium", timeStyle: "short" });
const clock = new Intl.DateTimeFormat("en-GB", { hour: "2-digit", minute: "2-digit", second: "2-digit" });

function when(iso: string): string {
  return time.format(new Date(iso));
}

const SEVERITY_STYLE: Record<Severity, string> = {
  high: "bg-rose-50 text-rose-700 ring-rose-600/20",
  medium: "bg-amber-50 text-amber-800 ring-amber-600/20",
  low: "bg-slate-100 text-slate-600 ring-slate-500/20",
};

function SeverityBadge({ severity }: { severity: Severity }) {
  return (
    <span className={`inline-flex rounded-md px-2 py-0.5 text-xs font-medium capitalize ring-1 ring-inset ${SEVERITY_STYLE[severity]}`}>
      {severity}
    </span>
  );
}

const WINDOWS = [
  { minutes: 30, label: "Last 30 minutes" },
  { minutes: 60, label: "Last hour" },
  { minutes: 240, label: "Last 4 hours" },
  { minutes: 1440, label: "Last 24 hours" },
];

function OpenIncidentForm() {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [title, setTitle] = useState("");
  const [description, setDescription] = useState("");
  const [severity, setSeverity] = useState<Severity>("medium");
  const [minutes, setMinutes] = useState(60);
  const open = useMutation({
    mutationFn: () =>
      api.openIncident({ title, description: description || undefined, severity, lookback_minutes: minutes }),
    onSuccess: (incident) => {
      queryClient.invalidateQueries({ queryKey: ["incidents"] });
      navigate(`/incidents/${incident.id}`);
    },
  });
  return (
    <form
      aria-label="Open an incident"
      className="space-y-4 rounded-xl border border-slate-200 bg-white p-5 shadow-sm"
      onSubmit={(e) => {
        e.preventDefault();
        open.mutate();
      }}
    >
      <div>
        <h2 className="text-base font-semibold">Investigate a problem</h2>
        <p className="mt-1 text-sm text-slate-500">
          NexusAI collects what its own records show for the period (failed calls to connected systems, event
          deliveries, document processing, agent runs, AI Chat answers, configuration changes) and proposes
          explanations that cite that evidence.
        </p>
      </div>
      <Field label="What is going wrong?">
        <input
          className={inputClass}
          value={title}
          onChange={(e) => setTitle(e.target.value)}
          placeholder="Tickets are not reaching ServiceNow"
          required
          minLength={3}
          maxLength={200}
        />
      </Field>
      <Field label="Details (optional)">
        <textarea className={inputClass} rows={2} value={description} onChange={(e) => setDescription(e.target.value)} maxLength={2000} />
      </Field>
      <div className="grid gap-4 sm:grid-cols-2">
        <Field label="Severity">
          <select className={inputClass} value={severity} onChange={(e) => setSeverity(e.target.value as Severity)}>
            <option value="low">Low</option>
            <option value="medium">Medium</option>
            <option value="high">High</option>
          </select>
        </Field>
        <Field label="Look at">
          <select className={inputClass} value={minutes} onChange={(e) => setMinutes(Number(e.target.value))}>
            {WINDOWS.map((w) => (
              <option key={w.minutes} value={w.minutes}>
                {w.label}
              </option>
            ))}
          </select>
        </Field>
      </div>
      <ErrorAlert message={errorText(open.error)} />
      <Button type="submit" disabled={open.isPending || title.trim().length < 3}>
        {open.isPending ? "Investigating…" : "Open and investigate"}
      </Button>
    </form>
  );
}

export function IncidentsPage() {
  const incidents = useQuery({ queryKey: ["incidents"], queryFn: api.listIncidents });
  return (
    <div className="mx-auto max-w-5xl space-y-6">
      <header>
        <h1 className="text-2xl font-semibold tracking-tight">Incidents</h1>
        <p className="mt-1 text-sm text-slate-500">
          Evidence is what the records show. Hypotheses are possible explanations and are never applied on their own:
          remediation is a ticket that a second manager approves.
        </p>
      </header>
      <OpenIncidentForm />
      <section aria-label="Incident list" className="rounded-xl border border-slate-200 bg-white shadow-sm">
        <h2 className="border-b border-slate-200 px-5 py-3 text-base font-semibold">Recent incidents</h2>
        {incidents.isError && (
          <div className="p-5">
            <ErrorAlert message={errorText(incidents.error)} />
          </div>
        )}
        {incidents.data && incidents.data.length === 0 && (
          <p className="px-5 py-4 text-sm text-slate-500">No incidents yet.</p>
        )}
        <ul className="divide-y divide-slate-100">
          {incidents.data?.map((i) => (
            <li key={i.id} className="px-5 py-3">
              <div className="flex flex-wrap items-center gap-2">
                <Link to={`/incidents/${i.id}`} className="font-medium text-brand-700 hover:underline">
                  {i.title}
                </Link>
                <SeverityBadge severity={i.severity} />
                <StatusBadge tone={i.status === "open" ? "error" : "ok"} label={i.status === "open" ? "Open" : "Resolved"} />
              </div>
              <p className="mt-1 text-xs text-slate-500">
                {when(i.window_start)} to {when(i.window_end)} · {i.evidence_count} evidence ·{" "}
                {i.hypothesis_count} hypotheses
              </p>
              {i.top_hypothesis && <p className="mt-1 text-sm text-slate-600">Top hypothesis: {i.top_hypothesis}</p>}
            </li>
          ))}
        </ul>
      </section>
    </div>
  );
}

// --- detail -------------------------------------------------------------------------------

function Section({ label, hint, children }: { label: string; hint?: string; children: React.ReactNode }) {
  return (
    <section aria-label={label} className="rounded-xl border border-slate-200 bg-white p-5 shadow-sm">
      <h2 className="text-base font-semibold">{label}</h2>
      {hint && <p className="mt-0.5 text-xs text-slate-500">{hint}</p>}
      <div className="mt-3">{children}</div>
    </section>
  );
}

function EvidenceTag({ id }: { id: string }) {
  return (
    <a href={`#evidence-${id}`} className="rounded bg-slate-100 px-1.5 py-0.5 font-mono text-xs text-slate-700 hover:bg-slate-200">
      {id}
    </a>
  );
}

function EvidenceList({ evidence }: { evidence: IncidentEvidence[] }) {
  if (evidence.length === 0)
    return <p className="text-sm text-slate-500">Nothing unusual in NexusAI's records for this period.</p>;
  return (
    <ul className="space-y-2">
      {evidence.map((e) => {
        const sample = (e.attributes.sample_error ?? e.attributes.last_error) as string | undefined;
        return (
          <li key={e.id} id={`evidence-${e.id}`} className="rounded-lg bg-slate-50 p-3">
            <div className="flex flex-wrap items-baseline gap-2">
              <span className="font-mono text-xs font-semibold text-slate-700">{e.id}</span>
              <span className="text-sm text-slate-900">{e.summary}</span>
            </div>
            <p className="mt-1 text-xs text-slate-500">
              {e.kind.replace(/_/g, " ")} · source: {e.source} ·{" "}
              {e.attributes.current_state ? "current state" : e.count > 1 ? `${when(e.first_at)} to ${when(e.last_at)}` : when(e.first_at)}
            </p>
            {sample && <p className="mt-1 font-mono text-xs text-slate-600">{sample}</p>}
          </li>
        );
      })}
    </ul>
  );
}

function Timeline({ incident }: { incident: Incident }) {
  if (incident.timeline.length === 0) return <p className="text-sm text-slate-500">No events to put in order.</p>;
  return (
    <ol className="relative space-y-3 border-l border-slate-200 pl-4">
      {incident.timeline.map((t, n) => (
        <li key={`${t.evidence_id}-${n}`} className="relative">
          <span className="absolute -left-[21px] top-1.5 h-2 w-2 rounded-full bg-brand-500" />
          <div className="flex flex-wrap items-baseline gap-2 text-sm">
            <time className="font-mono text-xs tabular-nums text-slate-500" dateTime={t.at}>
              {clock.format(new Date(t.at))}
            </time>
            <span>{t.text}</span>
            <EvidenceTag id={t.evidence_id} />
          </div>
        </li>
      ))}
    </ol>
  );
}

const CONFIDENCE_STYLE = {
  high: "text-rose-700",
  medium: "text-amber-800",
  low: "text-slate-500",
};

function Hypotheses({
  hypotheses,
  selected,
  onToggle,
  selectable,
}: {
  hypotheses: IncidentHypothesis[];
  selected: string[];
  onToggle: (id: string) => void;
  selectable: boolean;
}) {
  if (hypotheses.length === 0)
    return <p className="text-sm text-slate-500">No hypotheses: there is no evidence to explain.</p>;
  return (
    <ul className="space-y-3">
      {hypotheses.map((h) => (
        <li key={h.id} className="rounded-lg border border-dashed border-slate-300 p-3">
          <div className="flex items-start gap-3">
            {selectable && (
              <input
                type="checkbox"
                className="mt-1"
                aria-label={`Include ${h.id} in the remediation ticket`}
                checked={selected.includes(h.id)}
                onChange={() => onToggle(h.id)}
              />
            )}
            <div className="min-w-0 flex-1">
              <p className="text-sm">
                <span className="mr-2 font-mono text-xs font-semibold text-slate-700">{h.id}</span>
                {h.statement}
              </p>
              <p className="mt-1 flex flex-wrap items-center gap-1.5 text-xs text-slate-500">
                <span className={`font-medium ${CONFIDENCE_STYLE[h.confidence]}`}>{h.confidence} confidence</span>·
                supported by {h.evidence_ids.map((id) => <EvidenceTag key={id} id={id} />)}· by {h.generated_by}
              </p>
              {h.next_checks.length > 0 && (
                <ul className="mt-2 list-disc pl-5 text-xs text-slate-600">
                  {h.next_checks.map((c) => (
                    <li key={c}>{c}</li>
                  ))}
                </ul>
              )}
            </div>
          </div>
        </li>
      ))}
    </ul>
  );
}

function Remediation({ incident }: { incident: Incident }) {
  const r = incident.remediation;
  if (!r) return null;
  const tone = r.status === "completed" ? "ok" : r.status === "awaiting_approval" ? "pending" : "error";
  const label =
    r.status === "awaiting_approval" ? "Ticket waiting for approval" : `Remediation ${r.status.replace(/_/g, " ")}`;
  return (
    <div className="space-y-1">
      <StatusBadge tone={tone} label={label} />
      {r.status === "awaiting_approval" && (
        <p className="text-xs text-slate-500">
          Another manager or an org admin approves it on the <Link to="/approvals" className="text-brand-700 hover:underline">Approvals</Link> page.
        </p>
      )}
      {r.summary && <p className="text-sm text-slate-600">{r.summary}</p>}
    </div>
  );
}

export function IncidentDetailPage() {
  const { incidentId = "" } = useParams();
  const queryClient = useQueryClient();
  const incident = useQuery({ queryKey: ["incident", incidentId], queryFn: () => api.getIncident(incidentId) });
  const [selected, setSelected] = useState<string[]>([]);
  const [resolution, setResolution] = useState("");
  const refresh = (data: Incident) => {
    queryClient.setQueryData(["incident", incidentId], data);
    queryClient.invalidateQueries({ queryKey: ["incidents"] });
  };
  const reinvestigate = useMutation({ mutationFn: () => api.reinvestigateIncident(incidentId), onSuccess: refresh });
  const remediate = useMutation({ mutationFn: () => api.proposeRemediation(incidentId, selected), onSuccess: refresh });
  const resolve = useMutation({ mutationFn: () => api.resolveIncident(incidentId, resolution), onSuccess: refresh });

  if (incident.isError) return <ErrorAlert message={errorText(incident.error)} />;
  const i = incident.data;
  if (!i) return <p className="text-sm text-slate-500">Loading…</p>;
  const open = i.status === "open";
  const canRemediate = open && (!i.remediation || ["rejected", "expired", "failed"].includes(i.remediation.status));
  const mutationError = reinvestigate.error ?? remediate.error ?? resolve.error;

  return (
    <div className="mx-auto max-w-5xl space-y-6">
      <header className="space-y-2">
        <Link to="/incidents" className="text-sm text-brand-700 hover:underline">
          ← Incidents
        </Link>
        <div className="flex flex-wrap items-center gap-2">
          <h1 className="text-2xl font-semibold tracking-tight">{i.title}</h1>
          <SeverityBadge severity={i.severity} />
          <StatusBadge tone={open ? "error" : "ok"} label={open ? "Open" : "Resolved"} />
        </div>
        <p className="text-sm text-slate-500">
          Window {when(i.window_start)} to {when(i.window_end)} · opened by {i.opened_by_email ?? "unknown"} · investigated{" "}
          {when(i.investigated_at)}
        </p>
        {i.description && <p className="text-sm text-slate-700">{i.description}</p>}
        {open && (
          <Button variant="secondary" onClick={() => reinvestigate.mutate()} disabled={reinvestigate.isPending}>
            {reinvestigate.isPending ? "Investigating…" : "Investigate again"}
          </Button>
        )}
      </header>
      <ErrorAlert message={errorText(mutationError)} />

      <div className="grid gap-6 lg:grid-cols-2">
        <Section label="Evidence" hint="Facts from NexusAI's own records. Each item links to the rows it came from.">
          <EvidenceList evidence={i.evidence} />
        </Section>
        <Section label="Timeline" hint="The evidence in time order, in your local time.">
          <Timeline incident={i} />
        </Section>
      </div>

      <Section
        label="Hypotheses"
        hint={`Possible explanations, not facts. Written by ${i.analyzer}; each one must cite evidence.`}
      >
        <Hypotheses
          hypotheses={i.hypotheses}
          selected={selected}
          selectable={canRemediate}
          onToggle={(id) => setSelected((s) => (s.includes(id) ? s.filter((x) => x !== id) : [...s, id]))}
        />
      </Section>

      <Section label="Runbooks" hint="Matching passages from your organization's documents.">
        {i.runbooks.length === 0 ? (
          <p className="text-sm text-slate-500">No document matched. Upload your runbooks so they show up here.</p>
        ) : (
          <ul className="space-y-3">
            {i.runbooks.map((r) => (
              <li key={`${r.document_id}-${r.chunk_index}`} className="text-sm">
                <Link to={`/documents/${r.document_id}`} className="font-medium text-brand-700 hover:underline">
                  {r.document_title}
                </Link>
                {r.for_hypotheses.length > 0 && (
                  <span className="ml-2 text-xs text-slate-500">for {r.for_hypotheses.join(", ")}</span>
                )}
                <p className="mt-1 whitespace-pre-line text-slate-600">{r.excerpt}</p>
              </li>
            ))}
          </ul>
        )}
      </Section>

      <Section label="Remediation" hint="Nothing changes until a second person approves.">
        <div className="space-y-3">
          <Remediation incident={i} />
          {canRemediate && (
            <div className="space-y-2">
              <p className="text-sm text-slate-600">
                Propose a ticket with the evidence and{" "}
                {selected.length ? `hypotheses ${selected.join(", ")}` : "the top hypotheses"} (marked as not confirmed).
              </p>
              <Button onClick={() => remediate.mutate()} disabled={remediate.isPending}>
                Propose remediation ticket
              </Button>
            </div>
          )}
        </div>
      </Section>

      <Section label="Resolution">
        {open ? (
          <form
            className="space-y-3"
            onSubmit={(e) => {
              e.preventDefault();
              resolve.mutate();
            }}
          >
            <Field label="What fixed it?">
              <textarea
                className={inputClass}
                rows={2}
                value={resolution}
                onChange={(e) => setResolution(e.target.value)}
                minLength={3}
                maxLength={2000}
                required
              />
            </Field>
            <Button type="submit" variant="secondary" disabled={resolve.isPending || resolution.trim().length < 3}>
              Mark resolved
            </Button>
          </form>
        ) : (
          <p className="text-sm text-slate-700">
            <span>{i.resolution}</span>{" "}
            <span className="text-xs text-slate-500">({i.resolved_by_email}, {i.resolved_at && when(i.resolved_at)})</span>
          </p>
        )}
      </Section>
    </div>
  );
}
