// Public account pages reached from emails or the identity provider:
// forgot password, reset password, verify email and SSO completion.
import { useEffect, useRef, useState } from "react";
import { Link, useNavigate, useSearchParams } from "react-router-dom";

import { api, ApiError } from "../api/client";
import { useAuth } from "../auth/AuthContext";
import { Button, ErrorAlert, Field, inputClass } from "../components/ui";
import { AuthLayout } from "./AuthLayout";

function message(err: unknown): string {
  return err instanceof ApiError ? err.detail : "Could not reach the server";
}

function Done({ children }: { children: React.ReactNode }) {
  return (
    <p role="status" className="rounded-md bg-emerald-50 px-3 py-2 text-sm text-emerald-800 ring-1 ring-inset ring-emerald-600/20">
      {children}
    </p>
  );
}

export function ForgotPasswordPage() {
  const [email, setEmail] = useState("");
  const [sent, setSent] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  async function onSubmit(event: React.FormEvent) {
    event.preventDefault();
    setError(null);
    setSubmitting(true);
    try {
      setSent((await api.forgotPassword(email)).status);
    } catch (err) {
      setError(message(err));
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <AuthLayout title="Reset your password" subtitle="We'll email you a link to choose a new one.">
      {sent ? (
        <div className="space-y-4">
          <Done>{sent}</Done>
          <p className="text-sm text-slate-500">The link works once and expires in 30 minutes.</p>
        </div>
      ) : (
        <form onSubmit={onSubmit} className="space-y-4">
          <ErrorAlert message={error} />
          <Field label="Email">
            <input type="email" autoComplete="email" required className={inputClass} value={email} onChange={(e) => setEmail(e.target.value)} />
          </Field>
          <Button type="submit" disabled={submitting} className="w-full">
            {submitting ? "Sending…" : "Send reset link"}
          </Button>
        </form>
      )}
      <p className="mt-6 text-center text-sm">
        <Link to="/login" className="text-brand-600 hover:underline">
          Back to sign in
        </Link>
      </p>
    </AuthLayout>
  );
}

export function ResetPasswordPage() {
  const [params] = useSearchParams();
  const token = params.get("token") ?? "";
  const [password, setPassword] = useState("");
  const [confirm, setConfirm] = useState("");
  const [done, setDone] = useState(false);
  const [error, setError] = useState<string | null>(token ? null : "This link is incomplete. Request a new one.");
  const [submitting, setSubmitting] = useState(false);

  async function onSubmit(event: React.FormEvent) {
    event.preventDefault();
    if (password !== confirm) return setError("The passwords don't match");
    setError(null);
    setSubmitting(true);
    try {
      await api.resetPassword(token, password);
      setDone(true);
    } catch (err) {
      setError(message(err));
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <AuthLayout title="Choose a new password" subtitle="At least 12 characters. All your other sessions will be signed out.">
      {done ? (
        <div className="space-y-4">
          <Done>Your password was changed. Sign in with the new one.</Done>
          <Link to="/login" className="block text-center text-sm font-medium text-brand-600 hover:underline">
            Sign in
          </Link>
        </div>
      ) : (
        <form onSubmit={onSubmit} className="space-y-4">
          <ErrorAlert message={error} />
          <Field label="New password">
            <input type="password" autoComplete="new-password" required minLength={12} className={inputClass} value={password} onChange={(e) => setPassword(e.target.value)} />
          </Field>
          <Field label="Confirm new password">
            <input type="password" autoComplete="new-password" required minLength={12} className={inputClass} value={confirm} onChange={(e) => setConfirm(e.target.value)} />
          </Field>
          <Button type="submit" disabled={submitting || !token} className="w-full">
            {submitting ? "Saving…" : "Change password"}
          </Button>
        </form>
      )}
    </AuthLayout>
  );
}

export function VerifyEmailPage() {
  const [params] = useSearchParams();
  const token = params.get("token") ?? "";
  const { status, reloadMe } = useAuth();
  const [state, setState] = useState<"working" | "done" | "error">("working");
  const [error, setError] = useState<string | null>(null);
  const started = useRef(false);

  useEffect(() => {
    if (started.current) return; // React strict mode runs effects twice; the token is single use
    started.current = true;
    (async () => {
      try {
        if (!token) throw new Error("This link is incomplete.");
        await api.verifyEmail(token);
        setState("done");
      } catch (err) {
        setError(err instanceof ApiError ? err.detail : (err as Error).message);
        setState("error");
      }
    })();
  }, [token]);

  useEffect(() => {
    if (state === "done" && status === "authenticated") void reloadMe();
  }, [state, status, reloadMe]);

  return (
    <AuthLayout title="Verify your email" subtitle="Confirming that this address belongs to you.">
      {state === "working" && <p className="text-sm text-slate-500">Verifying…</p>}
      {state === "done" && <Done>Your email address is verified.</Done>}
      {state === "error" && <ErrorAlert message={error} />}
      <p className="mt-6 text-center text-sm">
        <Link to={status === "authenticated" ? "/" : "/login"} className="text-brand-600 hover:underline">
          {status === "authenticated" ? "Go to NexusAI" : "Sign in"}
        </Link>
      </p>
    </AuthLayout>
  );
}

/** The SSO callback set the refresh cookie; exchange it for a session and continue. */
export function SsoCompletePage() {
  const { resumeSession } = useAuth();
  const navigate = useNavigate();
  const [failed, setFailed] = useState(false);
  const started = useRef(false);

  useEffect(() => {
    if (started.current) return;
    started.current = true;
    (async () => {
      if (await resumeSession()) navigate("/", { replace: true });
      else setFailed(true);
    })();
  }, [resumeSession, navigate]);

  return (
    <AuthLayout title="Signing you in" subtitle="Finishing single sign-on.">
      {failed ? (
        <div className="space-y-4">
          <ErrorAlert message="The sign-in didn't complete. Please try again." />
          <Link to="/login" className="block text-center text-sm text-brand-600 hover:underline">
            Back to sign in
          </Link>
        </div>
      ) : (
        <p className="text-sm text-slate-500">One moment…</p>
      )}
    </AuthLayout>
  );
}
