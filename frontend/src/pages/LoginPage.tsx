import { useState } from "react";
import { Link, Navigate, useLocation, useNavigate, useSearchParams } from "react-router-dom";

import { api, ApiError } from "../api/client";
import { useAuth } from "../auth/AuthContext";
import { Button, ErrorAlert, Field, inputClass } from "../components/ui";
import { AuthLayout } from "./AuthLayout";

function message(err: unknown): string {
  return err instanceof ApiError ? err.detail : "Could not reach the server";
}

/** Second step of a password sign-in: authenticator code or a recovery code. */
function MfaStep({ mfaToken, onDone, onCancel }: { mfaToken: string; onDone: () => void; onCancel: () => void }) {
  const { completeMfa } = useAuth();
  const [useRecovery, setUseRecovery] = useState(false);
  const [code, setCode] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  async function onSubmit(event: React.FormEvent) {
    event.preventDefault();
    setError(null);
    setSubmitting(true);
    try {
      await completeMfa(mfaToken, useRecovery ? { recovery_code: code } : { code });
      onDone();
    } catch (err) {
      setError(message(err));
      setCode("");
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <form onSubmit={onSubmit} className="space-y-4" aria-label="Two-factor authentication">
      <ErrorAlert message={error} />
      <Field label={useRecovery ? "Recovery code" : "Authentication code"}>
        <input
          className={`${inputClass} font-mono tracking-widest`}
          inputMode={useRecovery ? "text" : "numeric"}
          autoComplete="one-time-code"
          autoFocus
          required
          maxLength={useRecovery ? 20 : 6}
          value={code}
          onChange={(e) => setCode(e.target.value.trim())}
          placeholder={useRecovery ? "abcde-12345" : "123456"}
        />
      </Field>
      <Button type="submit" disabled={submitting} className="w-full">
        {submitting ? "Checking…" : "Verify"}
      </Button>
      <div className="flex justify-between text-sm">
        <button
          type="button"
          className="text-brand-600 hover:underline"
          onClick={() => {
            setUseRecovery(!useRecovery);
            setCode("");
          }}
        >
          {useRecovery ? "Use the authenticator app" : "Use a recovery code"}
        </button>
        <button type="button" className="text-slate-500 hover:underline" onClick={onCancel}>
          Start over
        </button>
      </div>
    </form>
  );
}

export function LoginPage() {
  const { status, login } = useAuth();
  const navigate = useNavigate();
  const location = useLocation();
  const [params] = useSearchParams();
  const from = (location.state as { from?: string } | null)?.from ?? "/";
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(params.get("sso_error"));
  const [notice, setNotice] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [mfaToken, setMfaToken] = useState<string | null>(null);

  if (status === "authenticated") return <Navigate to={from} replace />;

  async function onSubmit(event: React.FormEvent) {
    event.preventDefault();
    setError(null);
    setNotice(null);
    setSubmitting(true);
    try {
      const challenge = await login(email, password);
      if (challenge) setMfaToken(challenge);
      else navigate(from, { replace: true });
    } catch (err) {
      setError(message(err));
    } finally {
      setSubmitting(false);
    }
  }

  async function signInWithSso() {
    setError(null);
    setNotice(null);
    if (!email.includes("@")) {
      setNotice("Enter your work email first, then choose single sign-on.");
      return;
    }
    try {
      const found = await api.ssoLookup(email);
      if (!found.sso || !found.organization) {
        setNotice("Single sign-on isn't set up for this email domain. Sign in with your password.");
        return;
      }
      window.location.assign(api.ssoStartUrl(found.organization, email));
    } catch (err) {
      setError(message(err));
    }
  }

  if (mfaToken) {
    return (
      <AuthLayout title="Two-factor authentication" subtitle="Enter the 6-digit code from your authenticator app.">
        <MfaStep
          mfaToken={mfaToken}
          onDone={() => navigate(from, { replace: true })}
          onCancel={() => {
            setMfaToken(null);
            setPassword("");
          }}
        />
      </AuthLayout>
    );
  }

  return (
    <AuthLayout title="Sign in" subtitle="Welcome back to your organization's workspace.">
      <form onSubmit={onSubmit} className="space-y-4">
        <ErrorAlert message={error} />
        {notice && (
          <p role="status" className="rounded-md bg-slate-50 px-3 py-2 text-sm text-slate-700 ring-1 ring-inset ring-slate-200">
            {notice}
          </p>
        )}
        <Field label="Email">
          <input
            type="email"
            autoComplete="email"
            required
            className={inputClass}
            value={email}
            onChange={(e) => setEmail(e.target.value)}
          />
        </Field>
        <Field label="Password">
          <input
            type="password"
            autoComplete="current-password"
            required
            className={inputClass}
            value={password}
            onChange={(e) => setPassword(e.target.value)}
          />
        </Field>
        <div className="flex justify-end">
          <Link to="/forgot-password" className="text-sm text-brand-600 hover:underline">
            Forgot password?
          </Link>
        </div>
        <Button type="submit" disabled={submitting} className="w-full">
          {submitting ? "Signing in…" : "Sign in"}
        </Button>
      </form>
      <div className="my-5 flex items-center gap-3 text-xs uppercase tracking-wide text-slate-400">
        <span className="h-px flex-1 bg-slate-200" /> or <span className="h-px flex-1 bg-slate-200" />
      </div>
      <Button type="button" variant="secondary" className="w-full" onClick={() => void signInWithSso()}>
        Sign in with SSO
      </Button>
      <p className="mt-6 text-center text-sm text-slate-500">
        New to NexusAI?{" "}
        <Link to="/register" className="font-medium text-brand-600 hover:underline">
          Create an organization
        </Link>
      </p>
    </AuthLayout>
  );
}
