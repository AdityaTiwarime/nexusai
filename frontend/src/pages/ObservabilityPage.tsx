import { useQuery } from "@tanstack/react-query";
import { useState } from "react";

import { api, ApiError, type ObservabilitySummary } from "../api/client";
import { StatusBadge } from "../components/StatusBadge";
import { ErrorAlert, inputClass } from "../components/ui";

const number = new Intl.NumberFormat("en-US");

function errorText(err: unknown): string | null {
  if (!err) return null;
  return err instanceof ApiError ? err.detail : "Something went wrong";
}

function ms(value: number | null): string {
  if (value === null) return "—";
  return value >= 1000 ? `${(value / 1000).toFixed(1)} s` : `${Math.round(value)} ms`;
}

function pct(value: number | null): string {
  return value === null ? "—" : `${(value * 100).toFixed(value === 1 || value === 0 ? 0 : 1)}%`;
}

function usd(value: number): string {
  if (value === 0) return "$0";
  return value < 0.01 ? `$${value.toFixed(4)}` : `$${value.toFixed(2)}`;
}

function Card({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <section aria-label={label} className="rounded-xl border border-slate-200 bg-white p-5 shadow-sm">
      <h2 className="text-base font-semibold">{label}</h2>
      <div className="mt-3">{children}</div>
    </section>
  );
}

function Kpi({ label, value, hint, warn }: { label: string; value: string; hint?: string; warn?: boolean }) {
  return (
    <div className="rounded-lg bg-slate-50 p-3">
      <dt className="text-xs uppercase tracking-wide text-slate-500">{label}</dt>
      <dd className={`mt-1 text-xl font-semibold tabular-nums ${warn ? "text-rose-700" : "text-slate-900"}`}>{value}</dd>
      {hint && <dd className="mt-0.5 text-xs text-slate-500">{hint}</dd>}
    </div>
  );
}

/** Questions per day as bars; the darker part is answered, the lighter part "no evidence". */
function DailyQuestions({ daily }: { daily: ObservabilitySummary["chat"]["daily"] }) {
  const max = Math.max(1, ...daily.map((d) => d.questions));
  return (
    <figure>
      <div className="flex h-32 items-end gap-1" role="img" aria-label="Questions per day">
        {daily.map((d) => {
          const answered = d.questions - d.no_evidence;
          return (
            <div key={d.day} className="flex h-full flex-1 flex-col justify-end" title={`${d.day}: ${d.questions} questions`}>
              <div className="bg-brand-100" style={{ height: `${(d.no_evidence / max) * 100}%` }} />
              <div className="rounded-t-sm bg-brand-600" style={{ height: `${(answered / max) * 100}%` }} />
            </div>
          );
        })}
      </div>
      <div className="mt-1 flex justify-between text-xs text-slate-500">
        <span>{daily[0]?.day}</span>
        <span>{daily[daily.length - 1]?.day}</span>
      </div>
      <figcaption className="mt-1 flex gap-4 text-xs text-slate-500">
        <span className="flex items-center gap-1">
          <span className="inline-block h-2 w-2 rounded-sm bg-brand-600" /> Answered
        </span>
        <span className="flex items-center gap-1">
          <span className="inline-block h-2 w-2 rounded-sm bg-brand-100" /> No evidence
        </span>
      </figcaption>
    </figure>
  );
}

function ChatCard({ chat }: { chat: ObservabilitySummary["chat"] }) {
  return (
    <div className="space-y-4">
      <dl className="grid gap-3 sm:grid-cols-4">
        <Kpi label="Questions" value={number.format(chat.questions)} hint={`${number.format(chat.answered)} answered`} />
        <Kpi
          label="No-evidence rate"
          value={pct(chat.no_evidence_rate)}
          hint="Answers withheld for lack of sources"
          warn={(chat.no_evidence_rate ?? 0) > 0.5}
        />
        <Kpi label="Latency p50 / p95" value={`${ms(chat.latency_p50_ms)} / ${ms(chat.latency_p95_ms)}`} />
        <Kpi
          label="Estimated cost"
          value={usd(chat.estimated_cost_usd)}
          hint={`${number.format(chat.input_tokens + chat.output_tokens)} tokens`}
        />
      </dl>
      {chat.questions > 0 ? <DailyQuestions daily={chat.daily} /> : <p className="text-sm text-slate-500">No questions in this period.</p>}
      {chat.by_model.length > 0 && (
        <table className="w-full text-left text-xs">
          <thead className="text-slate-500">
            <tr>
              <th className="pb-1 pr-3 font-medium">Model</th>
              <th className="pb-1 pr-3 text-right font-medium">Answers</th>
              <th className="pb-1 pr-3 text-right font-medium">Input tokens</th>
              <th className="pb-1 pr-3 text-right font-medium">Output tokens</th>
              <th className="pb-1 text-right font-medium">Est. cost</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-slate-100">
            {chat.by_model.map((m) => (
              <tr key={m.model}>
                <td className="py-1.5 pr-3 font-mono">{m.model}</td>
                <td className="py-1.5 pr-3 text-right tabular-nums">{number.format(m.answers)}</td>
                <td className="py-1.5 pr-3 text-right tabular-nums">{number.format(m.input_tokens)}</td>
                <td className="py-1.5 pr-3 text-right tabular-nums">{number.format(m.output_tokens)}</td>
                <td className="py-1.5 text-right tabular-nums">{usd(m.estimated_cost_usd)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>
  );
}

function Counts({ counts, empty }: { counts: Record<string, number>; empty: string }) {
  const entries = Object.entries(counts).sort((a, b) => b[1] - a[1]);
  if (entries.length === 0) return <p className="text-sm text-slate-500">{empty}</p>;
  return (
    <ul className="flex flex-wrap gap-2">
      {entries.map(([name, count]) => (
        <li key={name} className="rounded-md bg-slate-100 px-2 py-1 text-xs text-slate-700">
          {name.replace(/_/g, " ")}: <span className="font-semibold tabular-nums">{number.format(count)}</span>
        </li>
      ))}
    </ul>
  );
}

function Connectors({ rows }: { rows: ObservabilitySummary["connectors"] }) {
  if (rows.length === 0) return <p className="text-sm text-slate-500">No calls to connected systems in this period.</p>;
  return (
    <table className="w-full text-left text-xs">
      <thead className="text-slate-500">
        <tr>
          <th className="pb-1 pr-3 font-medium">System</th>
          <th className="pb-1 pr-3 text-right font-medium">Calls</th>
          <th className="pb-1 pr-3 text-right font-medium">Success</th>
          <th className="pb-1 pr-3 text-right font-medium">p95 latency</th>
          <th className="pb-1 text-right font-medium">Avg attempts</th>
        </tr>
      </thead>
      <tbody className="divide-y divide-slate-100">
        {rows.map((c) => (
          <tr key={c.kind}>
            <td className="py-1.5 pr-3 capitalize">{c.kind}</td>
            <td className="py-1.5 pr-3 text-right tabular-nums">{number.format(c.calls)}</td>
            <td className={`py-1.5 pr-3 text-right tabular-nums ${(c.success_rate ?? 1) < 0.95 ? "text-rose-700" : ""}`}>
              {pct(c.success_rate)}
            </td>
            <td className="py-1.5 pr-3 text-right tabular-nums">{ms(c.latency_p95_ms)}</td>
            <td className="py-1.5 text-right tabular-nums">{c.avg_attempts ?? "—"}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

export function ObservabilityPage() {
  const [days, setDays] = useState(7);
  const summary = useQuery({
    queryKey: ["observability", days],
    queryFn: () => api.observabilitySummary(days),
    refetchInterval: 30_000,
  });
  const s = summary.data;

  return (
    <div className="mx-auto max-w-5xl space-y-6">
      <header className="flex flex-wrap items-end justify-between gap-3">
        <div>
          <h1 className="text-2xl font-semibold tracking-tight">Observability</h1>
          <p className="mt-1 text-sm text-slate-500">
            How AI Chat, agents, connected systems and background processing are doing for your organization.
            Platform-wide metrics, traces and alerts live in Grafana and Jaeger.
          </p>
        </div>
        <label className="flex items-center gap-2 text-sm text-slate-700">
          Period
          <select className={`${inputClass} w-auto`} value={days} onChange={(e) => setDays(Number(e.target.value))}>
            <option value={1}>Today</option>
            <option value={7}>Last 7 days</option>
            <option value={30}>Last 30 days</option>
          </select>
        </label>
      </header>
      {summary.isError && <ErrorAlert message={errorText(summary.error)} />}
      {!s && !summary.isError && <p className="text-sm text-slate-500">Loading…</p>}
      {s && (
        <>
          <div className="flex flex-wrap gap-2">
            {s.tracing_enabled ? (
              <StatusBadge tone="ok" label="Tracing on: responses carry an X-Trace-ID" />
            ) : (
              <StatusBadge tone="pending" label="Tracing off (set NEXUS_OTEL_EXPORTER_OTLP_ENDPOINT)" />
            )}
            {s.pipeline.event_dead_letters > 0 && (
              <StatusBadge tone="error" label={`${s.pipeline.event_dead_letters} event dead letters`} />
            )}
          </div>
          <Card label="AI Chat">
            <ChatCard chat={s.chat} />
          </Card>
          <Card label="Agents and approvals">
            <div className="space-y-3">
              <Counts counts={s.agents.runs_by_status} empty="No agent runs in this period." />
              <dl className="grid gap-3 sm:grid-cols-2">
                <Kpi label="Waiting for approval" value={number.format(s.agents.approvals_pending)} />
                <Kpi
                  label="Median approval wait"
                  value={s.agents.approval_wait_p50_minutes === null ? "—" : `${s.agents.approval_wait_p50_minutes} min`}
                />
              </dl>
            </div>
          </Card>
          <Card label="Connected systems">
            <Connectors rows={s.connectors} />
          </Card>
          <Card label="Background processing">
            <div className="space-y-3">
              <Counts counts={s.pipeline.documents_by_status} empty="No documents yet." />
              <dl className="grid gap-3 sm:grid-cols-4">
                <Kpi label="Jobs failed" value={number.format(s.pipeline.jobs_failed)} warn={s.pipeline.jobs_failed > 0} />
                <Kpi label="Jobs retried" value={number.format(s.pipeline.jobs_retried)} />
                <Kpi
                  label="Event dead letters"
                  value={number.format(s.pipeline.event_dead_letters)}
                  warn={s.pipeline.event_dead_letters > 0}
                />
                <Kpi label="Events retrying" value={number.format(s.pipeline.event_retrying)} />
              </dl>
            </div>
          </Card>
        </>
      )}
    </div>
  );
}
