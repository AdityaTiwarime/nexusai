// Typed API client.
//
// Auth model:
// - The access token lives only in memory (this module), never in localStorage,
//   so a script injected into the page can't read it from storage.
// - The refresh token is an httpOnly cookie the browser sends to /api/v1/auth/*.
// - On a 401, the client refreshes once (sharing one in-flight refresh between
//   parallel requests) and retries; if that fails the user is signed out.

const API_BASE = import.meta.env.VITE_API_BASE_URL ?? "/api/v1";

export class ApiError extends Error {
  constructor(
    message: string,
    public readonly status: number,
    public readonly requestId: string | null,
    public readonly body: unknown,
  ) {
    super(message);
    this.name = "ApiError";
  }

  /** A human-readable message from FastAPI's error body. */
  get detail(): string {
    const body = this.body as { detail?: unknown } | null;
    const detail = body?.detail;
    if (typeof detail === "string") return detail;
    if (detail && typeof detail === "object" && "message" in detail) {
      return String((detail as { message: unknown }).message);
    }
    if (Array.isArray(detail) && detail.length > 0) {
      const first = detail[0] as { msg?: string; loc?: unknown[] };
      const field = Array.isArray(first.loc) ? String(first.loc[first.loc.length - 1]) : "";
      const msg = (first.msg ?? "Invalid input").replace(/^Value error, /, "");
      return field && field !== "body" ? `${field}: ${msg}` : msg;
    }
    return this.message;
  }
}

let accessToken: string | null = null;
let refreshInFlight: Promise<boolean> | null = null;
let onSessionExpired: (() => void) | null = null;

export const tokenStore = {
  get: () => accessToken,
  set: (token: string | null) => {
    accessToken = token;
  },
  onExpired: (handler: (() => void) | null) => {
    onSessionExpired = handler;
  },
};

async function rawRequest(path: string, init: RequestInit = {}): Promise<Response> {
  const headers = new Headers(init.headers);
  headers.set("Accept", "application/json");
  // FormData bodies (file uploads) need the browser to set the multipart boundary itself.
  if (init.body && !(init.body instanceof FormData) && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }
  if (accessToken) headers.set("Authorization", `Bearer ${accessToken}`);
  return fetch(`${API_BASE}${path}`, { ...init, headers, credentials: "same-origin" });
}

async function parse<T>(path: string, response: Response): Promise<T> {
  if (response.status === 204) return undefined as T;
  const body: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    throw new ApiError(
      `Request to ${path} failed with ${response.status}`,
      response.status,
      response.headers.get("x-request-id"),
      body,
    );
  }
  return body as T;
}

/** Exchange the refresh cookie for a new access token. Returns false if signed out. */
export async function refreshSession(): Promise<boolean> {
  refreshInFlight ??= (async () => {
    try {
      const response = await fetch(`${API_BASE}/auth/refresh`, {
        method: "POST",
        credentials: "same-origin",
        headers: { Accept: "application/json" },
      });
      if (!response.ok) {
        accessToken = null;
        return false;
      }
      const body = (await response.json()) as TokenResponse;
      accessToken = body.access_token;
      return true;
    } catch {
      accessToken = null;
      return false;
    } finally {
      refreshInFlight = null;
    }
  })();
  return refreshInFlight;
}

async function send(path: string, init: RequestInit = {}): Promise<Response> {
  let response = await rawRequest(path, init);
  if (response.status === 401 && accessToken && !path.startsWith("/auth/")) {
    if (await refreshSession()) {
      response = await rawRequest(path, init);
    } else {
      onSessionExpired?.();
    }
  }
  return response;
}

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  return parse<T>(path, await send(path, init));
}

/** Download a file that needs the Authorization header (so a plain <a href> won't do). */
async function download(path: string, filename: string): Promise<void> {
  const response = await send(path);
  if (!response.ok) await parse<never>(path, response);
  const url = URL.createObjectURL(await response.blob());
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  link.click();
  URL.revokeObjectURL(url);
}

// --- types -----------------------------------------------------------------------

export type CheckStatus = "ok" | "error";
export type Role = "super_admin" | "org_admin" | "manager" | "employee";
export type DocRole = Exclude<Role, "super_admin">;

export interface CheckResult {
  status: CheckStatus | "disabled";
  /** false = the platform keeps working without it (e.g. Redis for rate limiting). */
  critical?: boolean;
  latency_ms: number | null;
  error: string | null;
}

export interface ReadyResponse {
  status: CheckStatus;
  checks: Record<string, CheckResult>;
}

export interface SystemInfo {
  name: string;
  version: string;
  environment: string;
  answer_provider?: "extractive" | "openai";
  chat_model?: string | null;
  embedding_provider?: string;
}

export interface TokenResponse {
  access_token: string;
  token_type: string;
  expires_in: number;
}

export interface User {
  id: string;
  organization_id: string | null;
  email: string;
  full_name: string;
  role: Role;
  is_active: boolean;
  last_login_at: string | null;
  created_at: string;
}

export interface Organization {
  id: string;
  name: string;
  slug: string;
  is_active: boolean;
  require_mfa?: boolean;
  created_at: string;
}

export interface AccountState {
  email_verified: boolean;
  mfa_enabled: boolean;
  mfa_setup_required: boolean;
  sso_only: boolean;
}

export interface Me {
  user: User;
  organization: Organization | null;
  account?: AccountState;
}

export interface LoginResponse {
  access_token: string | null;
  token_type: string;
  expires_in: number | null;
  mfa_required: boolean;
  mfa_token: string | null;
}

export interface MfaStatus {
  enabled: boolean;
  required_by_organization: boolean;
  recovery_codes_remaining: number;
}

export interface SsoConnection {
  id: string;
  issuer: string;
  client_id: string;
  email_domains: string[];
  enabled: boolean;
  enforce_sso: boolean;
  auto_provision: boolean;
  default_role: "employee" | "manager";
  redirect_uri: string;
  login_url: string;
  updated_at: string;
}

export interface SsoConnectionInput {
  issuer: string;
  client_id: string;
  client_secret?: string;
  email_domains: string[];
  enabled: boolean;
  enforce_sso: boolean;
  auto_provision: boolean;
  default_role: "employee" | "manager";
}

export interface AuditLog {
  id: string;
  actor_id: string | null;
  actor_email: string | null;
  action: string;
  target_type: string | null;
  target_id: string | null;
  ip_address: string | null;
  request_id: string | null;
  details: Record<string, unknown>;
  created_at: string;
}

export interface AuditLogPage {
  items: AuditLog[];
  total: number;
  limit: number;
  offset: number;
}

export interface RegisterInput {
  organization_name: string;
  full_name: string;
  email: string;
  password: string;
}

export interface NewUserInput {
  email: string;
  full_name: string;
  password: string;
  role: Exclude<Role, "super_admin">;
}

export interface UserUpdateInput {
  full_name?: string;
  role?: Exclude<Role, "super_admin">;
  is_active?: boolean;
}

export type DocumentStatus = "queued" | "processing" | "ready" | "failed";

export interface DocumentVersion {
  id: string;
  version: number;
  original_filename: string;
  size_bytes: number;
  sha256: string;
  uploaded_by: string | null;
  created_at: string;
}

export interface DocumentSummary {
  id: string;
  title: string;
  file_type: string;
  min_role: DocRole;
  status: DocumentStatus;
  current_version: number;
  chunk_count: number;
  page_count: number | null;
  error: string | null;
  metadata: Record<string, unknown>;
  uploaded_by: string | null;
  uploaded_by_email: string | null;
  created_at: string;
  updated_at: string;
  processed_at: string | null;
}

export interface DocumentDetail extends DocumentSummary {
  versions: DocumentVersion[];
}

export interface DocumentPage {
  items: DocumentSummary[];
  total: number;
  limit: number;
  offset: number;
  status_counts: Partial<Record<DocumentStatus, number>>;
}

export interface Chunk {
  chunk_index: number;
  content: string;
  page_start: number | null;
  page_end: number | null;
  char_count: number;
}

export interface ChunkPage {
  items: Chunk[];
  total: number;
  limit: number;
  offset: number;
}

export interface SearchResult {
  document_id: string;
  document_title: string;
  chunk_index: number;
  page_start: number | null;
  page_end: number | null;
  content: string;
  score: number;
  similarity: number;
  keyword_match: boolean;
}

export interface SearchResponse {
  query: string;
  results: SearchResult[];
  candidates: number;
}

export interface Citation {
  number: number;
  available: boolean;
  document_id: string | null;
  document_title: string | null;
  chunk_index: number | null;
  page_start: number | null;
  page_end: number | null;
  snippet: string | null;
}

export interface ChatMessage {
  id: string;
  role: "user" | "assistant";
  content: string;
  status: "answered" | "no_evidence" | null;
  citations: Citation[];
  model: string | null;
  input_tokens: number | null;
  output_tokens: number | null;
  latency_ms: number | null;
  created_at: string;
}

export interface Conversation {
  id: string;
  title: string;
  created_at: string;
  updated_at: string;
}

export interface ConversationDetail extends Conversation {
  messages: ChatMessage[];
}

export interface AskResponse {
  conversation_id: string;
  question: ChatMessage;
  answer: ChatMessage;
}

export type RunStatus = "awaiting_approval" | "executing" | "completed" | "rejected" | "expired" | "failed";
export type StepStatus = "planned" | "done" | "failed" | "awaiting_approval" | "rejected" | "skipped";
export type ApprovalStatus = "pending" | "approved" | "rejected" | "expired";

export interface AgentStep {
  index: number;
  tool: string;
  args: Record<string, unknown>;
  reason: string;
  mutating: boolean;
  status: StepStatus;
  result: Record<string, unknown> | null;
  error: string | null;
}

export interface AgentRun {
  id: string;
  request: string;
  status: RunStatus;
  planner: string;
  steps: AgentStep[];
  summary: string | null;
  error: string | null;
  requested_by: string | null;
  requested_by_email: string | null;
  created_at: string;
  updated_at: string;
  completed_at: string | null;
  approval: {
    id: string;
    status: ApprovalStatus;
    expires_at: string;
    decided_by_email: string | null;
    decided_at: string | null;
    comment: string | null;
  } | null;
}

export interface Approval {
  id: string;
  agent_run_id: string;
  status: ApprovalStatus;
  request: string;
  actions: { index: number; tool: string; args: Record<string, unknown>; reason: string }[];
  requested_by_email: string | null;
  expires_at: string;
  decided_by_email: string | null;
  decided_at: string | null;
  comment: string | null;
  created_at: string;
}

export type IntegrationKind = "servicenow" | "salesforce" | "email";

export interface Integration {
  id: string;
  kind: IntegrationKind;
  label: string;
  name: string;
  base_url: string;
  config: Record<string, unknown>;
  secret_fields: string[];
  status: "active" | "disabled";
  health_status: "unknown" | "ok" | "error";
  health_checked_at: string | null;
  last_error: string | null;
  webhook_url: string | null;
  created_at: string;
  webhook_secret?: string | null;
}

export interface IntegrationInput {
  kind: IntegrationKind;
  name: string;
  base_url: string;
  config?: Record<string, unknown>;
  secrets: Record<string, string>;
}

export interface IntegrationCall {
  id: string;
  operation: string;
  outcome: "success" | "failure";
  http_status: number | null;
  attempts: number;
  latency_ms: number;
  error: string | null;
  created_at: string;
}

export interface DomainEvent {
  id: string;
  type: string;
  version: number;
  payload: Record<string, unknown>;
  occurred_at: string;
  published_at: string | null;
}

export interface PipelineStatus {
  unpublished: number;
  oldest_unpublished_seconds: number | null;
  retrying: number;
  dead: number;
  redis: "ok" | "error";
  stream_length: number | null;
  groups: { name: string; pending: number; lag: number | null }[];
}

export interface EventDailyCount {
  day: string;
  type: string;
  count: number;
}

export interface EventFailure {
  consumer: string;
  consumer_label: string;
  event_id: string;
  event_type: string;
  status: "dead" | "retrying";
  attempts: number;
  next_attempt_at: string | null;
  last_error: string | null;
  updated_at: string;
}

export interface WebhookSubscription {
  id: string;
  name: string;
  url: string;
  event_types: string[];
  status: "active" | "disabled";
  last_delivery_at: string | null;
  last_delivery_status: string | null;
  created_at: string;
  secret?: string | null;
}

export interface IncidentEvidence {
  id: string;
  kind: string;
  source: string;
  summary: string;
  first_at: string;
  last_at: string;
  count: number;
  attributes: Record<string, unknown>;
  refs: { type: string; id: string }[];
}

export interface IncidentTimelineEntry {
  at: string;
  kind: string;
  text: string;
  evidence_id: string;
}

export interface IncidentHypothesis {
  id: string;
  statement: string;
  confidence: "low" | "medium" | "high";
  evidence_ids: string[];
  next_checks: string[];
  runbook_query: string;
  generated_by: string;
}

export interface IncidentRunbook {
  document_id: string;
  document_title: string;
  chunk_index: number;
  page_start: number | null;
  excerpt: string;
  score: number;
  for_hypotheses: string[];
}

export type Severity = "low" | "medium" | "high";

export interface IncidentBrief {
  id: string;
  title: string;
  severity: Severity;
  status: "open" | "resolved";
  window_start: string;
  window_end: string;
  evidence_count: number;
  hypothesis_count: number;
  top_hypothesis: string | null;
  created_at: string;
  resolved_at: string | null;
}

export interface Incident {
  id: string;
  title: string;
  description: string | null;
  severity: Severity;
  status: "open" | "resolved";
  window_start: string;
  window_end: string;
  analyzer: string;
  investigated_at: string;
  evidence: IncidentEvidence[];
  timeline: IncidentTimelineEntry[];
  hypotheses: IncidentHypothesis[];
  runbooks: IncidentRunbook[];
  remediation: {
    run_id: string;
    status: string;
    approval_id: string | null;
    approval_status: string | null;
    summary: string | null;
  } | null;
  opened_by_email: string | null;
  resolved_by_email: string | null;
  resolved_at: string | null;
  resolution: string | null;
  created_at: string;
}

export interface IncidentInput {
  title: string;
  description?: string;
  severity: Severity;
  lookback_minutes: number;
}

export interface ObservabilitySummary {
  days: number;
  since: string;
  tracing_enabled: boolean;
  chat: {
    questions: number;
    answered: number;
    no_evidence: number;
    no_evidence_rate: number | null;
    latency_p50_ms: number | null;
    latency_p95_ms: number | null;
    input_tokens: number;
    output_tokens: number;
    estimated_cost_usd: number;
    by_model: { model: string; answers: number; input_tokens: number; output_tokens: number; estimated_cost_usd: number }[];
    daily: { day: string; questions: number; no_evidence: number; tokens: number }[];
  };
  agents: { runs_by_status: Record<string, number>; approvals_pending: number; approval_wait_p50_minutes: number | null };
  connectors: {
    kind: string;
    calls: number;
    failures: number;
    success_rate: number | null;
    latency_p95_ms: number | null;
    avg_attempts: number | null;
  }[];
  pipeline: {
    documents_by_status: Record<string, number>;
    jobs_failed: number;
    jobs_retried: number;
    event_dead_letters: number;
    event_retrying: number;
  };
}

// --- endpoints ---------------------------------------------------------------------

const json = (body: unknown): RequestInit => ({ method: "POST", body: JSON.stringify(body) });

export const api = {
  live: () => request<{ status: "ok" }>("/health/live"),
  // A 503 from /health/ready still carries the per-check details we want to show.
  ready: async (): Promise<ReadyResponse> => {
    try {
      return await request<ReadyResponse>("/health/ready");
    } catch (err) {
      if (err instanceof ApiError && err.status === 503 && err.body) {
        return err.body as ReadyResponse;
      }
      throw err;
    }
  },
  systemInfo: () => request<SystemInfo>("/system/info"),

  login: (email: string, password: string) =>
    request<LoginResponse>("/auth/login", json({ email, password })),
  loginMfa: (mfaToken: string, factor: { code: string } | { recovery_code: string }) =>
    request<TokenResponse>("/auth/login/mfa", json({ mfa_token: mfaToken, ...factor })),
  verifyEmail: (token: string) => request<void>("/auth/verify-email", json({ token })),
  resendVerification: () => request<{ status: string }>("/auth/verify-email/resend", { method: "POST" }),
  forgotPassword: (email: string) => request<{ status: string }>("/auth/password/forgot", json({ email })),
  resetPassword: (token: string, password: string) =>
    request<void>("/auth/password/reset", json({ token, password })),
  changePassword: (current_password: string, new_password: string) =>
    request<void>("/auth/password/change", json({ current_password, new_password })),
  mfaStatus: () => request<MfaStatus>("/auth/mfa"),
  mfaSetup: () => request<{ secret: string; otpauth_uri: string }>("/auth/mfa/setup", { method: "POST" }),
  mfaEnable: (code: string) => request<{ recovery_codes: string[] }>("/auth/mfa/enable", json({ code })),
  mfaDisable: (password: string, code: string) => request<void>("/auth/mfa/disable", json({ password, code })),
  mfaRecoveryCodes: (password: string) =>
    request<{ recovery_codes: string[] }>("/auth/mfa/recovery-codes", json({ password })),
  ssoLookup: (email: string) =>
    request<{ sso: boolean; organization: string | null }>(`/auth/sso/lookup?email=${encodeURIComponent(email)}`),
  ssoStartUrl: (organization: string, loginHint?: string) =>
    `${API_BASE}/auth/sso/${encodeURIComponent(organization)}/start` +
    (loginHint ? `?login_hint=${encodeURIComponent(loginHint)}` : ""),
  updateOrgSecurity: (require_mfa: boolean) =>
    request<Organization>("/organizations/current/security", {
      method: "PATCH",
      body: JSON.stringify({ require_mfa }),
    }),
  getSso: () => request<SsoConnection | null>("/organizations/current/sso"),
  saveSso: (input: SsoConnectionInput) =>
    request<SsoConnection>("/organizations/current/sso", { method: "PUT", body: JSON.stringify(input) }),
  deleteSso: () => request<void>("/organizations/current/sso", { method: "DELETE" }),
  register: (input: RegisterInput) => request<TokenResponse>("/auth/register", json(input)),
  logout: () => request<void>("/auth/logout", { method: "POST" }),
  me: () => request<Me>("/auth/me"),

  listUsers: () => request<User[]>("/users"),
  createUser: (input: NewUserInput) => request<User>("/users", json(input)),
  updateUser: (id: string, input: UserUpdateInput) =>
    request<User>(`/users/${id}`, { method: "PATCH", body: JSON.stringify(input) }),

  auditLogs: (params: { limit?: number; offset?: number; action?: string } = {}) => {
    const query = new URLSearchParams();
    if (params.limit) query.set("limit", String(params.limit));
    if (params.offset) query.set("offset", String(params.offset));
    if (params.action) query.set("action", params.action);
    const qs = query.toString();
    return request<AuditLogPage>(`/audit-logs${qs ? `?${qs}` : ""}`);
  },

  listDocuments: (
    params: { limit?: number; offset?: number; status?: DocumentStatus; q?: string } = {},
  ) => {
    const query = new URLSearchParams();
    if (params.limit) query.set("limit", String(params.limit));
    if (params.offset) query.set("offset", String(params.offset));
    if (params.status) query.set("status", params.status);
    if (params.q) query.set("q", params.q);
    const qs = query.toString();
    return request<DocumentPage>(`/documents${qs ? `?${qs}` : ""}`);
  },
  getDocument: (id: string) => request<DocumentDetail>(`/documents/${id}`),
  uploadDocument: (file: File, options: { title?: string; min_role?: DocRole } = {}) => {
    const form = new FormData();
    form.append("file", file);
    if (options.title) form.append("title", options.title);
    if (options.min_role) form.append("min_role", options.min_role);
    return request<DocumentDetail>("/documents", { method: "POST", body: form });
  },
  uploadVersion: (id: string, file: File) => {
    const form = new FormData();
    form.append("file", file);
    return request<DocumentDetail>(`/documents/${id}/versions`, { method: "POST", body: form });
  },
  updateDocument: (id: string, input: { title?: string; min_role?: DocRole }) =>
    request<DocumentDetail>(`/documents/${id}`, { method: "PATCH", body: JSON.stringify(input) }),
  reprocessDocument: (id: string) =>
    request<DocumentDetail>(`/documents/${id}/reprocess`, { method: "POST" }),
  deleteDocument: (id: string) => request<void>(`/documents/${id}`, { method: "DELETE" }),
  documentChunks: (id: string, params: { limit?: number; offset?: number } = {}) =>
    request<ChunkPage>(
      `/documents/${id}/chunks?limit=${params.limit ?? 20}&offset=${params.offset ?? 0}`,
    ),
  search: (query: string, limit = 10) => request<SearchResponse>("/search", json({ query, limit })),
  ask: (question: string, conversationId?: string) =>
    request<AskResponse>(
      "/chat/ask",
      json(conversationId ? { question, conversation_id: conversationId } : { question }),
    ),
  listConversations: () => request<Conversation[]>("/conversations"),
  getConversation: (id: string) => request<ConversationDetail>(`/conversations/${id}`),
  renameConversation: (id: string, title: string) =>
    request<Conversation>(`/conversations/${id}`, { method: "PATCH", body: JSON.stringify({ title }) }),
  deleteConversation: (id: string) => request<void>(`/conversations/${id}`, { method: "DELETE" }),

  startRun: (text: string) => request<AgentRun>("/agents/runs", json({ request: text })),
  listRuns: () => request<AgentRun[]>("/agents/runs"),
  getRun: (id: string) => request<AgentRun>(`/agents/runs/${id}`),
  retryRun: (id: string) => request<AgentRun>(`/agents/runs/${id}/retry`, { method: "POST" }),
  listApprovals: (status?: ApprovalStatus) =>
    request<Approval[]>(`/approvals${status ? `?status=${status}` : ""}`),
  decide: (id: string, decision: "approve" | "reject", comment?: string) =>
    request<AgentRun>(`/approvals/${id}/${decision}`, json(comment ? { comment } : {})),

  listIntegrations: () => request<Integration[]>("/integrations"),
  createIntegration: (input: IntegrationInput) => request<Integration>("/integrations", json(input)),
  updateIntegration: (id: string, input: Partial<Omit<IntegrationInput, "kind">> & { status?: "active" | "disabled" }) =>
    request<Integration>(`/integrations/${id}`, { method: "PATCH", body: JSON.stringify(input) }),
  deleteIntegration: (id: string) => request<void>(`/integrations/${id}`, { method: "DELETE" }),
  testIntegration: (id: string) => request<Integration>(`/integrations/${id}/test`, { method: "POST" }),
  rotateWebhookSecret: (id: string) =>
    request<Integration>(`/integrations/${id}/rotate-webhook-secret`, { method: "POST" }),
  integrationCalls: (id: string) => request<IntegrationCall[]>(`/integrations/${id}/calls`),

  eventTypes: () => request<Record<string, number>>("/events/types"),
  listEvents: (type?: string) => request<DomainEvent[]>(`/events${type ? `?type=${encodeURIComponent(type)}` : ""}`),
  eventStatus: () => request<PipelineStatus>("/events/status"),
  eventStats: (days = 7) => request<EventDailyCount[]>(`/events/stats?days=${days}`),
  eventFailures: () => request<EventFailure[]>("/events/failures"),
  replayEvent: (consumer: string, eventId: string) =>
    request<{ status: string }>("/events/failures/replay", json({ consumer, event_id: eventId })),
  listSubscriptions: () => request<WebhookSubscription[]>("/events/subscriptions"),
  createSubscription: (input: { name: string; url: string; event_types: string[] }) =>
    request<WebhookSubscription>("/events/subscriptions", json(input)),
  updateSubscription: (id: string, status: "active" | "disabled") =>
    request<WebhookSubscription>(`/events/subscriptions/${id}`, { method: "PATCH", body: JSON.stringify({ status }) }),
  deleteSubscription: (id: string) => request<void>(`/events/subscriptions/${id}`, { method: "DELETE" }),

  observabilitySummary: (days = 7) => request<ObservabilitySummary>(`/observability/summary?days=${days}`),

  listIncidents: () => request<IncidentBrief[]>("/incidents"),
  getIncident: (id: string) => request<Incident>(`/incidents/${id}`),
  openIncident: (input: IncidentInput) => request<Incident>("/incidents", json(input)),
  reinvestigateIncident: (id: string) => request<Incident>(`/incidents/${id}/investigate`, { method: "POST" }),
  proposeRemediation: (id: string, hypothesisIds?: string[]) =>
    request<Incident>(`/incidents/${id}/remediation`, json(hypothesisIds?.length ? { hypothesis_ids: hypothesisIds } : {})),
  resolveIncident: (id: string, resolution: string) =>
    request<Incident>(`/incidents/${id}/resolve`, json({ resolution })),

  downloadDocument: (id: string, version: DocumentVersion) =>
    download(`/documents/${id}/download?version=${version.version}`, version.original_filename),
};
