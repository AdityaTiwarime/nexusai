import { useQueryClient } from "@tanstack/react-query";
import { createContext, useCallback, useContext, useEffect, useMemo, useState } from "react";

import { api, refreshSession, tokenStore, type Me, type RegisterInput, type Role } from "../api/client";

type Status = "loading" | "authenticated" | "anonymous";

interface AuthState {
  status: Status;
  me: Me | null;
  /** Returns an MFA challenge token when a second factor is needed, otherwise null. */
  login: (email: string, password: string) => Promise<string | null>;
  completeMfa: (mfaToken: string, factor: { code: string } | { recovery_code: string }) => Promise<void>;
  /** Pick up a session whose refresh cookie was set elsewhere (SSO callback). */
  resumeSession: () => Promise<boolean>;
  reloadMe: () => Promise<void>;
  register: (input: RegisterInput) => Promise<void>;
  logout: () => Promise<void>;
  hasRole: (...roles: Role[]) => boolean;
}

const AuthContext = createContext<AuthState | null>(null);

export function AuthProvider({ children }: { children: React.ReactNode }) {
  const queryClient = useQueryClient();
  const [status, setStatus] = useState<Status>("loading");
  const [me, setMe] = useState<Me | null>(null);

  const signOutLocally = useCallback(() => {
    tokenStore.set(null);
    setMe(null);
    setStatus("anonymous");
    queryClient.clear();
  }, [queryClient]);

  const loadMe = useCallback(async () => {
    const profile = await api.me();
    setMe(profile);
    setStatus("authenticated");
  }, []);

  // On page load, try to resume the session from the httpOnly refresh cookie.
  useEffect(() => {
    tokenStore.onExpired(signOutLocally);
    let cancelled = false;
    (async () => {
      const ok = await refreshSession();
      if (cancelled) return;
      if (!ok) return signOutLocally();
      try {
        await loadMe();
      } catch {
        if (!cancelled) signOutLocally();
      }
    })();
    return () => {
      cancelled = true;
      tokenStore.onExpired(null);
    };
  }, [loadMe, signOutLocally]);

  const value = useMemo<AuthState>(
    () => ({
      status,
      me,
      login: async (email, password) => {
        const result = await api.login(email, password);
        if (result.mfa_required && result.mfa_token) return result.mfa_token;
        tokenStore.set(result.access_token);
        await loadMe();
        return null;
      },
      completeMfa: async (mfaToken, factor) => {
        const tokens = await api.loginMfa(mfaToken, factor);
        tokenStore.set(tokens.access_token);
        await loadMe();
      },
      resumeSession: async () => {
        if (!(await refreshSession())) return false;
        await loadMe();
        return true;
      },
      reloadMe: loadMe,
      register: async (input) => {
        const tokens = await api.register(input);
        tokenStore.set(tokens.access_token);
        await loadMe();
      },
      logout: async () => {
        try {
          await api.logout();
        } finally {
          signOutLocally();
        }
      },
      hasRole: (...roles) => !!me && roles.includes(me.user.role),
    }),
    [status, me, loadMe, signOutLocally],
  );

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth(): AuthState {
  const ctx = useContext(AuthContext);
  if (!ctx) throw new Error("useAuth must be used inside <AuthProvider>");
  return ctx;
}
