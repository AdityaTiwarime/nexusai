import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import QRCode from "qrcode";
import { useEffect, useState } from "react";

import { api, ApiError, type SsoConnectionInput } from "../api/client";
import { useAuth } from "../auth/AuthContext";
import { StatusBadge } from "../components/StatusBadge";
import { Button, ErrorAlert, Field, inputClass } from "../components/ui";

function errorText(err: unknown): string | null {
  if (!err) return null;
  return err instanceof ApiError ? err.detail : "Something went wrong";
}

function Card({ label, hint, children }: { label: string; hint?: string; children: React.ReactNode }) {
  return (
    <section aria-label={label} className="rounded-xl border border-slate-200 bg-white p-5 shadow-sm">
      <h2 className="text-base font-semibold">{label}</h2>
      {hint && <p className="mt-0.5 text-sm text-slate-500">{hint}</p>}
      <div className="mt-4">{children}</div>
    </section>
  );
}

function RecoveryCodes({ codes }: { codes: string[] }) {
  return (
    <div className="space-y-2 rounded-lg bg-amber-50 p-4 ring-1 ring-inset ring-amber-600/20">
      <p className="text-sm font-medium text-amber-900">
        Save these recovery codes somewhere safe. Each works once, and they won't be shown again.
      </p>
      <ul aria-label="Recovery codes" className="grid grid-cols-2 gap-1 font-mono text-sm text-slate-800 sm:grid-cols-5">
        {codes.map((c) => (
          <li key={c}>{c}</li>
        ))}
      </ul>
    </div>
  );
}

function QrCode({ uri }: { uri: string }) {
  const [src, setSrc] = useState<string | null>(null);
  useEffect(() => {
    let live = true;
    QRCode.toDataURL(uri, { margin: 1, width: 180 })
      .then((url) => live && setSrc(url))
      .catch(() => live && setSrc(null));
    return () => {
      live = false;
    };
  }, [uri]);
  return src ? (
    <img src={src} alt="QR code for your authenticator app" width={180} height={180} className="rounded-md ring-1 ring-slate-200" />
  ) : null;
}

function TwoFactor() {
  const { reloadMe } = useAuth();
  const queryClient = useQueryClient();
  const status = useQuery({ queryKey: ["mfa"], queryFn: api.mfaStatus });
  const [setup, setSetup] = useState<{ secret: string; otpauth_uri: string } | null>(null);
  const [code, setCode] = useState("");
  const [password, setPassword] = useState("");
  const [codes, setCodes] = useState<string[] | null>(null);
  const refresh = async () => {
    await queryClient.invalidateQueries({ queryKey: ["mfa"] });
    await reloadMe();
  };
  const start = useMutation({ mutationFn: api.mfaSetup, onSuccess: setSetup });
  const enable = useMutation({
    mutationFn: () => api.mfaEnable(code),
    onSuccess: async (result) => {
      setCodes(result.recovery_codes);
      setSetup(null);
      setCode("");
      await refresh();
    },
  });
  const disable = useMutation({
    mutationFn: () => api.mfaDisable(password, code),
    onSuccess: async () => {
      setPassword("");
      setCode("");
      setCodes(null);
      await refresh();
    },
  });
  const regenerate = useMutation({
    mutationFn: () => api.mfaRecoveryCodes(password),
    onSuccess: (result) => {
      setCodes(result.recovery_codes);
      setPassword("");
      void queryClient.invalidateQueries({ queryKey: ["mfa"] });
    },
  });
  const s = status.data;
  const error = start.error ?? enable.error ?? disable.error ?? regenerate.error ?? status.error;

  return (
    <Card label="Two-factor authentication" hint="A code from an authenticator app is needed at every password sign-in.">
      <div className="space-y-4">
        <ErrorAlert message={errorText(error)} />
        {s && (
          <div className="flex flex-wrap gap-2">
            <StatusBadge tone={s.enabled ? "ok" : "pending"} label={s.enabled ? "On" : "Off"} />
            {s.required_by_organization && <StatusBadge tone="error" label="Required by your organization" />}
            {s.enabled && <StatusBadge tone="pending" label={`${s.recovery_codes_remaining} recovery codes left`} />}
          </div>
        )}
        {codes && <RecoveryCodes codes={codes} />}

        {s && !s.enabled && !setup && (
          <Button onClick={() => start.mutate()} disabled={start.isPending}>
            Set up two-factor authentication
          </Button>
        )}
        {setup && (
          <form
            className="space-y-4"
            aria-label="Confirm two-factor setup"
            onSubmit={(e) => {
              e.preventDefault();
              enable.mutate();
            }}
          >
            <ol className="list-decimal space-y-1 pl-5 text-sm text-slate-700">
              <li>Scan the QR code with Google Authenticator, Microsoft Authenticator, 1Password or similar.</li>
              <li>Or enter the key by hand, or open the link on your phone.</li>
              <li>Type the 6-digit code the app shows.</li>
            </ol>
            <div className="flex flex-wrap items-start gap-4">
              <QrCode uri={setup.otpauth_uri} />
              <div className="space-y-2 text-sm">
                <p>
                  Key: <code className="rounded bg-slate-100 px-1.5 py-0.5 font-mono">{setup.secret}</code>
                </p>
                <a href={setup.otpauth_uri} className="text-brand-600 hover:underline">
                  Open in authenticator app
                </a>
              </div>
            </div>
            <Field label="Code from the app">
              <input
                className={`${inputClass} w-40 font-mono tracking-widest`}
                inputMode="numeric"
                autoComplete="one-time-code"
                maxLength={6}
                required
                value={code}
                onChange={(e) => setCode(e.target.value.trim())}
              />
            </Field>
            <Button type="submit" disabled={enable.isPending || code.length !== 6}>
              Turn on
            </Button>
          </form>
        )}

        {s?.enabled && (
          <div className="grid gap-4 sm:grid-cols-2">
            <form
              className="space-y-3"
              aria-label="New recovery codes"
              onSubmit={(e) => {
                e.preventDefault();
                regenerate.mutate();
              }}
            >
              <Field label="Password (for new recovery codes)">
                <input type="password" className={inputClass} value={password} onChange={(e) => setPassword(e.target.value)} required />
              </Field>
              <Button type="submit" variant="secondary" disabled={regenerate.isPending || !password}>
                New recovery codes
              </Button>
            </form>
            {!s.required_by_organization && (
              <form
                className="space-y-3"
                aria-label="Turn off two-factor"
                onSubmit={(e) => {
                  e.preventDefault();
                  disable.mutate();
                }}
              >
                <Field label="Current code (to turn off)">
                  <input
                    className={`${inputClass} font-mono`}
                    inputMode="numeric"
                    maxLength={6}
                    value={code}
                    onChange={(e) => setCode(e.target.value.trim())}
                    required
                  />
                </Field>
                <Button type="submit" variant="secondary" disabled={disable.isPending || !password || code.length !== 6}>
                  Turn off
                </Button>
                <p className="text-xs text-slate-500">Uses the password entered on the left.</p>
              </form>
            )}
          </div>
        )}
      </div>
    </Card>
  );
}

function ChangePassword() {
  const [current, setCurrent] = useState("");
  const [next, setNext] = useState("");
  const change = useMutation({
    mutationFn: () => api.changePassword(current, next),
    onSuccess: () => {
      setCurrent("");
      setNext("");
    },
  });
  return (
    <Card label="Password" hint="Changing it signs out your other sessions.">
      <form
        className="grid gap-3 sm:grid-cols-3 sm:items-end"
        onSubmit={(e) => {
          e.preventDefault();
          change.mutate();
        }}
      >
        <Field label="Current password">
          <input type="password" autoComplete="current-password" className={inputClass} value={current} onChange={(e) => setCurrent(e.target.value)} required />
        </Field>
        <Field label="New password">
          <input type="password" autoComplete="new-password" minLength={12} className={inputClass} value={next} onChange={(e) => setNext(e.target.value)} required />
        </Field>
        <Button type="submit" disabled={change.isPending}>
          Change password
        </Button>
      </form>
      <div className="mt-3">
        <ErrorAlert message={errorText(change.error)} />
        {change.isSuccess && <StatusBadge tone="ok" label="Password changed; other sessions were signed out" />}
      </div>
    </Card>
  );
}

/** The signed-in user's own account security. */
export function SecurityPage() {
  const { me } = useAuth();
  const account = me?.account;
  return (
    <div className="mx-auto max-w-3xl space-y-6">
      <header>
        <h1 className="text-2xl font-semibold tracking-tight">Account security</h1>
        <p className="mt-1 text-sm text-slate-500">{me?.user.email}</p>
      </header>
      {account?.mfa_setup_required && (
        <div role="alert" className="rounded-md bg-amber-50 px-4 py-3 text-sm text-amber-900 ring-1 ring-inset ring-amber-600/20">
          Your organization requires two-factor authentication. Set it up to continue using NexusAI.
        </div>
      )}
      {account?.sso_only ? (
        <Card label="Single sign-on">
          <p className="text-sm text-slate-700">
            You sign in through your organization's identity provider, which handles your password and two-factor
            authentication.
          </p>
        </Card>
      ) : (
        <>
          <TwoFactor />
          <ChangePassword />
        </>
      )}
    </div>
  );
}

const EMPTY_SSO: SsoConnectionInput = {
  issuer: "",
  client_id: "",
  client_secret: "",
  email_domains: [],
  enabled: true,
  enforce_sso: false,
  auto_provision: true,
  default_role: "employee",
};

function Toggle({ label, hint, checked, onChange }: { label: string; hint: string; checked: boolean; onChange: (v: boolean) => void }) {
  return (
    <label className="flex items-start gap-3 text-sm">
      <input type="checkbox" className="mt-1" checked={checked} onChange={(e) => onChange(e.target.checked)} />
      <span>
        <span className="font-medium text-slate-900">{label}</span>
        <span className="block text-slate-500">{hint}</span>
      </span>
    </label>
  );
}

/** Organization-wide sign-in policy: required MFA and OIDC single sign-on (org admins). */
export function OrgSecurityPage() {
  const { me, reloadMe } = useAuth();
  const queryClient = useQueryClient();
  const sso = useQuery({ queryKey: ["sso"], queryFn: api.getSso });
  const [form, setForm] = useState<SsoConnectionInput>(EMPTY_SSO);
  const [domains, setDomains] = useState("");

  useEffect(() => {
    if (sso.data) {
      const { issuer, client_id, email_domains, enabled, enforce_sso, auto_provision, default_role } = sso.data;
      setForm({ issuer, client_id, client_secret: "", email_domains, enabled, enforce_sso, auto_provision, default_role });
      setDomains(email_domains.join(", "));
    }
  }, [sso.data]);

  const requireMfa = useMutation({
    mutationFn: (value: boolean) => api.updateOrgSecurity(value),
    onSuccess: () => void reloadMe(),
  });
  const save = useMutation({
    mutationFn: () =>
      api.saveSso({
        ...form,
        client_secret: form.client_secret || undefined,
        email_domains: domains.split(/[\s,]+/).filter(Boolean),
      }),
    onSuccess: (data) => queryClient.setQueryData(["sso"], data),
  });
  const remove = useMutation({
    mutationFn: api.deleteSso,
    onSuccess: () => {
      queryClient.setQueryData(["sso"], null);
      setForm(EMPTY_SSO);
      setDomains("");
    },
  });
  const set = <K extends keyof SsoConnectionInput>(key: K, value: SsoConnectionInput[K]) => setForm((f) => ({ ...f, [key]: value }));

  return (
    <div className="mx-auto max-w-3xl space-y-6">
      <header>
        <h1 className="text-2xl font-semibold tracking-tight">Sign-in policy</h1>
        <p className="mt-1 text-sm text-slate-500">How people in {me?.organization?.name} sign in to NexusAI.</p>
      </header>

      <Card label="Two-factor authentication" hint="Members who sign in with a password must set up an authenticator app.">
        <Toggle
          label="Require two-factor authentication"
          hint="Members without it can only reach the setup page until they turn it on. Turn it on for yourself first."
          checked={!!me?.organization?.require_mfa}
          onChange={(value) => requireMfa.mutate(value)}
        />
        <div className="mt-3">
          <ErrorAlert message={errorText(requireMfa.error)} />
        </div>
      </Card>

      <Card label="Single sign-on (OpenID Connect)" hint="Okta, Microsoft Entra ID, Google Workspace or any OIDC provider.">
        <form
          className="space-y-4"
          aria-label="Single sign-on settings"
          onSubmit={(e) => {
            e.preventDefault();
            save.mutate();
          }}
        >
          {sso.data && (
            <dl className="grid gap-2 rounded-lg bg-slate-50 p-3 text-xs">
              <div>
                <dt className="text-slate-500">Redirect URI (register this in your provider)</dt>
                <dd className="font-mono">{sso.data.redirect_uri}</dd>
              </div>
              <div>
                <dt className="text-slate-500">Sign-in link for your people</dt>
                <dd className="font-mono">{sso.data.login_url}</dd>
              </div>
            </dl>
          )}
          <Field label="Issuer URL">
            <input className={inputClass} value={form.issuer} onChange={(e) => set("issuer", e.target.value)} placeholder="https://your-company.okta.com" required />
          </Field>
          <div className="grid gap-4 sm:grid-cols-2">
            <Field label="Client ID">
              <input className={inputClass} value={form.client_id} onChange={(e) => set("client_id", e.target.value)} required />
            </Field>
            <Field label={sso.data ? "Client secret (leave empty to keep)" : "Client secret"}>
              <input type="password" className={inputClass} value={form.client_secret ?? ""} onChange={(e) => set("client_secret", e.target.value)} required={!sso.data} autoComplete="off" />
            </Field>
          </div>
          <Field label="Email domains (your verified admins' domains)">
            <input className={inputClass} value={domains} onChange={(e) => setDomains(e.target.value)} placeholder="acme.com" required />
          </Field>
          <Field label="Role for new people">
            <select className={inputClass} value={form.default_role} onChange={(e) => set("default_role", e.target.value as "employee" | "manager")}>
              <option value="employee">Employee</option>
              <option value="manager">Manager</option>
            </select>
          </Field>
          <div className="space-y-3">
            <Toggle label="Enabled" hint="Show 'Sign in with SSO' for these domains." checked={form.enabled} onChange={(v) => set("enabled", v)} />
            <Toggle label="Create accounts on first sign-in" hint="Otherwise an admin must add people first." checked={form.auto_provision} onChange={(v) => set("auto_provision", v)} />
            <Toggle
              label="Require SSO"
              hint="Turns off password sign-in and password reset for members. Org admins keep their password as a break-glass account."
              checked={form.enforce_sso}
              onChange={(v) => set("enforce_sso", v)}
            />
          </div>
          <ErrorAlert message={errorText(save.error ?? remove.error)} />
          {save.isSuccess && <StatusBadge tone="ok" label="Saved; the provider's configuration was checked" />}
          <div className="flex gap-3">
            <Button type="submit" disabled={save.isPending}>
              {save.isPending ? "Checking provider…" : "Save"}
            </Button>
            {sso.data && (
              <Button type="button" variant="secondary" onClick={() => remove.mutate()} disabled={remove.isPending}>
                Remove SSO
              </Button>
            )}
          </div>
        </form>
      </Card>
    </div>
  );
}
