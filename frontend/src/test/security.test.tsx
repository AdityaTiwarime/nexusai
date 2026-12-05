import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { vi } from "vitest";

import type { Me } from "../api/client";
import { jsonResponse, makeMe, mockApi, renderApp, signedInRoutes } from "./helpers";

const anonymous = {
  "POST /auth/refresh": jsonResponse({ detail: "Not signed in" }, 401),
  "GET /health/live": jsonResponse({ status: "ok" }),
};

function withAccount(account: Partial<NonNullable<Me["account"]>>, role: Me["user"]["role"] = "employee"): Me {
  return {
    ...makeMe(role),
    account: { email_verified: true, mfa_enabled: false, mfa_setup_required: false, sso_only: false, ...account },
  };
}

function bodyOf(spy: ReturnType<typeof mockApi>, path: string) {
  const call = spy.mock.calls.find(([url, init]) => String(url).endsWith(path) && init?.body);
  return JSON.parse(String(call![1]!.body));
}

describe("Sign-in with two-factor authentication", () => {
  it("asks for the authenticator code after the password, then signs in", async () => {
    const spy = mockApi({
      ...anonymous,
      "POST /auth/login": jsonResponse({ access_token: null, token_type: "bearer", expires_in: null, mfa_required: true, mfa_token: "challenge-1" }),
      "POST /auth/login/mfa": jsonResponse({ access_token: "token-2", token_type: "bearer", expires_in: 900 }),
      "GET /auth/me": jsonResponse(withAccount({ mfa_enabled: true })),
      "GET /system/info": jsonResponse({ name: "NexusAI", version: "1.0.0", environment: "local" }),
      "GET /health/ready": jsonResponse({ status: "ok", checks: {} }),
    });
    renderApp("/login");
    fireEvent.change(await screen.findByLabelText("Email"), { target: { value: "asha@acme.com" } });
    fireEvent.change(screen.getByLabelText("Password"), { target: { value: "Correct-Horse-Battery-9" } });
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));

    const form = await screen.findByRole("form", { name: "Two-factor authentication" });
    fireEvent.click(within(form).getByRole("button", { name: "Use a recovery code" }));
    fireEvent.click(within(form).getByRole("button", { name: "Use the authenticator app" }));
    fireEvent.change(within(form).getByLabelText("Authentication code"), { target: { value: "123456" } });
    fireEvent.click(within(form).getByRole("button", { name: "Verify" }));

    expect(await screen.findByRole("button", { name: "Sign out" })).toBeInTheDocument();
    expect(bodyOf(spy, "/auth/login/mfa")).toEqual({ mfa_token: "challenge-1", code: "123456" });
  });

  it("shows the error and stays on the code step when the code is wrong", async () => {
    mockApi({
      ...anonymous,
      "POST /auth/login": jsonResponse({ access_token: null, token_type: "bearer", expires_in: null, mfa_required: true, mfa_token: "c" }),
      "POST /auth/login/mfa": jsonResponse({ detail: "Invalid code" }, 401),
    });
    renderApp("/login");
    fireEvent.change(await screen.findByLabelText("Email"), { target: { value: "asha@acme.com" } });
    fireEvent.change(screen.getByLabelText("Password"), { target: { value: "x" } });
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));
    fireEvent.change(await screen.findByLabelText("Authentication code"), { target: { value: "000000" } });
    fireEvent.click(screen.getByRole("button", { name: "Verify" }));
    expect(await screen.findByText("Invalid code")).toBeInTheDocument();
  });
});

describe("Single sign-on", () => {
  it("looks up the email domain and sends the browser to the identity provider", async () => {
    const assign = vi.fn();
    vi.spyOn(window, "location", "get").mockReturnValue({ ...window.location, assign });
    mockApi({ ...anonymous, "GET /auth/sso/lookup": jsonResponse({ sso: true, organization: "acme-corp" }) });
    renderApp("/login");
    fireEvent.change(await screen.findByLabelText("Email"), { target: { value: "carol@acme.com" } });
    fireEvent.click(screen.getByRole("button", { name: "Sign in with SSO" }));
    await waitFor(() => expect(assign).toHaveBeenCalledWith("/api/v1/auth/sso/acme-corp/start?login_hint=carol%40acme.com"));
  });

  it("explains when a domain has no SSO, and shows errors from the provider", async () => {
    mockApi({ ...anonymous, "GET /auth/sso/lookup": jsonResponse({ sso: false, organization: null }) });
    renderApp("/login?sso_error=Your%20email%20domain%20isn't%20allowed");
    expect(await screen.findByText("Your email domain isn't allowed")).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Email"), { target: { value: "bob@other.com" } });
    fireEvent.click(screen.getByRole("button", { name: "Sign in with SSO" }));
    expect(await screen.findByText(/isn't set up for this email domain/)).toBeInTheDocument();
  });

  it("finishes the sign-in from the refresh cookie set by the callback", async () => {
    mockApi({ ...signedInRoutes("employee"), "GET /auth/me": jsonResponse(withAccount({ sso_only: true })) });
    renderApp("/sso/complete");
    expect(await screen.findByRole("button", { name: "Sign out" })).toBeInTheDocument();
  });
});

describe("Password reset and email verification", () => {
  it("requests a reset link and gets the same answer for any email", async () => {
    const spy = mockApi({
      ...anonymous,
      "POST /auth/password/forgot": jsonResponse({ status: "If an account exists for this email, a reset link is on its way." }, 202),
    });
    renderApp("/forgot-password");
    fireEvent.change(await screen.findByLabelText("Email"), { target: { value: "asha@acme.com" } });
    fireEvent.click(screen.getByRole("button", { name: "Send reset link" }));
    expect(await screen.findByText(/a reset link is on its way/)).toBeInTheDocument();
    expect(bodyOf(spy, "/auth/password/forgot")).toEqual({ email: "asha@acme.com" });
  });

  it("sets a new password with the emailed token", async () => {
    const spy = mockApi({ ...anonymous, "POST /auth/password/reset": jsonResponse(null, 204) });
    renderApp("/reset-password?token=tok-123");
    fireEvent.change(await screen.findByLabelText("New password"), { target: { value: "Brand-New-Passphrase-42" } });
    fireEvent.change(screen.getByLabelText("Confirm new password"), { target: { value: "Different-Passphrase-1" } });
    fireEvent.click(screen.getByRole("button", { name: "Change password" }));
    expect(await screen.findByText("The passwords don't match")).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Confirm new password"), { target: { value: "Brand-New-Passphrase-42" } });
    fireEvent.click(screen.getByRole("button", { name: "Change password" }));
    expect(await screen.findByText(/Your password was changed/)).toBeInTheDocument();
    expect(bodyOf(spy, "/auth/password/reset")).toEqual({ token: "tok-123", password: "Brand-New-Passphrase-42" });
  });

  it("verifies the email from the link exactly once", async () => {
    const spy = mockApi({ ...anonymous, "POST /auth/verify-email": jsonResponse(null, 204) });
    renderApp("/verify-email?token=tok-9");
    expect(await screen.findByText("Your email address is verified.")).toBeInTheDocument();
    expect(spy.mock.calls.filter(([url]) => String(url).endsWith("/auth/verify-email"))).toHaveLength(1);
  });

  it("reminds unverified users and resends the link", async () => {
    const spy = mockApi({
      ...signedInRoutes("employee"),
      "GET /auth/me": jsonResponse(withAccount({ email_verified: false })),
      "POST /auth/verify-email/resend": jsonResponse({ status: "sent" }, 202),
    });
    renderApp("/");
    expect(await screen.findByText(/Please verify your email address/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Resend link" }));
    expect(await screen.findByText("New link sent.")).toBeInTheDocument();
    expect(spy.mock.calls.some(([url]) => String(url).endsWith("/verify-email/resend"))).toBe(true);
  });
});

describe("Account security", () => {
  it("sends members to MFA setup when the organization requires it", async () => {
    mockApi({
      ...signedInRoutes("employee"),
      "GET /auth/me": jsonResponse(withAccount({ mfa_setup_required: true })),
      "GET /auth/mfa": jsonResponse({ enabled: false, required_by_organization: true, recovery_codes_remaining: 0 }),
    });
    renderApp("/documents");
    expect(await screen.findByRole("heading", { name: "Account security" })).toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent("requires two-factor authentication");
  });

  it("sets up MFA and shows the recovery codes once", async () => {
    const codes = Array.from({ length: 10 }, (_, i) => `aaaa${i}-bbbbb`);
    const spy = mockApi({
      ...signedInRoutes("employee"),
      "GET /auth/me": jsonResponse(withAccount({})),
      "GET /auth/mfa": jsonResponse({ enabled: false, required_by_organization: false, recovery_codes_remaining: 0 }),
      "POST /auth/mfa/setup": jsonResponse({ secret: "JBSWY3DPEHPK3PXP", otpauth_uri: "otpauth://totp/NexusAI%3Aasha%40acme.com?secret=JBSWY3DPEHPK3PXP" }),
      "POST /auth/mfa/enable": jsonResponse({ recovery_codes: codes }),
    });
    renderApp("/account/security");
    fireEvent.click(await screen.findByRole("button", { name: "Set up two-factor authentication" }));
    const form = await screen.findByRole("form", { name: "Confirm two-factor setup" });
    expect(within(form).getByText("JBSWY3DPEHPK3PXP")).toBeInTheDocument();
    expect(within(form).getByRole("link", { name: "Open in authenticator app" })).toHaveAttribute("href", expect.stringMatching(/^otpauth:\/\/totp\//));
    fireEvent.change(within(form).getByLabelText("Code from the app"), { target: { value: "654321" } });
    fireEvent.click(within(form).getByRole("button", { name: "Turn on" }));
    const list = await screen.findByRole("list", { name: "Recovery codes" });
    expect(within(list).getAllByRole("listitem")).toHaveLength(10);
    expect(bodyOf(spy, "/auth/mfa/enable")).toEqual({ code: "654321" });
  });

  it("hides password and MFA settings for SSO accounts", async () => {
    mockApi({ ...signedInRoutes("employee"), "GET /auth/me": jsonResponse(withAccount({ sso_only: true })) });
    renderApp("/account/security");
    expect(await screen.findByText(/You sign in through your organization's identity provider/)).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Password" })).not.toBeInTheDocument();
  });
});

describe("Sign-in policy (org admins)", () => {
  it("saves an SSO connection and shows the redirect URI", async () => {
    const saved = {
      id: "sso-1",
      issuer: "https://acme.okta.com",
      client_id: "nexusai",
      email_domains: ["acme.com"],
      enabled: true,
      enforce_sso: true,
      auto_provision: true,
      default_role: "employee",
      redirect_uri: "https://nexus.example/api/v1/auth/sso/callback",
      login_url: "https://nexus.example/api/v1/auth/sso/acme-corp/start",
      updated_at: "2026-12-03T10:00:00Z",
    };
    const spy = mockApi({
      ...signedInRoutes("org_admin"),
      "GET /auth/me": jsonResponse(withAccount({ mfa_enabled: true }, "org_admin")),
      "GET /organizations/current/sso": jsonResponse(null),
      "PUT /organizations/current/sso": jsonResponse(saved),
    });
    renderApp("/settings/security");
    const form = await screen.findByRole("form", { name: "Single sign-on settings" });
    fireEvent.change(within(form).getByLabelText("Issuer URL"), { target: { value: "https://acme.okta.com" } });
    fireEvent.change(within(form).getByLabelText("Client ID"), { target: { value: "nexusai" } });
    fireEvent.change(within(form).getByLabelText("Client secret"), { target: { value: "s3cret" } });
    fireEvent.change(within(form).getByLabelText(/Email domains/), { target: { value: "acme.com, acme.io" } });
    fireEvent.click(within(form).getByLabelText(/Require SSO/));
    fireEvent.click(within(form).getByRole("button", { name: "Save" }));
    expect(await within(form).findByText(saved.redirect_uri)).toBeInTheDocument();
    expect(bodyOf(spy, "/organizations/current/sso")).toMatchObject({
      issuer: "https://acme.okta.com",
      client_secret: "s3cret",
      email_domains: ["acme.com", "acme.io"],
      enforce_sso: true,
    });
  });

  it("is only for org admins", async () => {
    mockApi({ ...signedInRoutes("manager"), "GET /auth/me": jsonResponse(withAccount({}, "manager")) });
    renderApp("/settings/security");
    await waitFor(() => expect(screen.queryByRole("heading", { name: "Sign-in policy" })).not.toBeInTheDocument());
    expect(screen.queryByRole("link", { name: "Sign-in Policy" })).not.toBeInTheDocument();
  });
});
