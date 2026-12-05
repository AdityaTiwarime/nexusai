# Account security (Phase 10, part 2)

Email verification, password reset and change, two-factor authentication (TOTP), OpenID Connect single sign-on, and malware scanning of uploads.

## Email verification and password reset

| | How |
|---|---|
| Tokens | 256 random bits, sent in a link to `NEXUS_PUBLIC_APP_URL`. Only a SHA-256 hash is stored (`account_tokens`). Single use, bound to a purpose (`verify_email` or `reset_password`), short-lived (48 h / 30 min). A new link invalidates the older ones. |
| Verification | Sent on sign-up and when an admin adds someone. Unverified users see a banner with "Resend link". `NEXUS_REQUIRE_EMAIL_VERIFICATION=true` blocks sign-in until verified; that check runs only after the password was right, so it tells a guesser nothing. |
| Forgot password | Always the same answer, whether or not the email has an account; the email is sent in the background, so response time doesn't give it away either. Rate limited per IP and per email. |
| Reset / change | Password policy re-checked; reusing the current password refused; **every session is signed out** (all refresh tokens revoked); the user gets a "your password was changed" email. A refused reset doesn't burn the link. |
| Sending | `NEXUS_MAIL_BACKEND`: `smtp` (any provider, STARTTLS optional; Mailpit locally), `log` (development) or `memory` (tests). A failed send is logged, never shown, so it can't reveal which accounts exist. |

Accounts that existed before this migration are marked verified at their creation time, so running deployments don't lock anyone out.

## Two-factor authentication (TOTP)

```mermaid
sequenceDiagram
    participant B as Browser
    participant A as API
    B->>A: POST /auth/login (email, password)
    A-->>B: {mfa_required, mfa_token} (5-minute challenge, no cookie)
    B->>A: POST /auth/login/mfa (mfa_token, code or recovery code)
    A-->>B: access token + refresh cookie
```

- **RFC 6238** (SHA-1, 6 digits, 30 s), implemented in `app/modules/auth/totp.py` and checked against the RFC's test vectors. Works with Google Authenticator, Microsoft Authenticator, 1Password and others. Setup shows a QR code, the key and an `otpauth://` link.
- The secret is **encrypted at rest** (Fernet, `NEXUS_ENCRYPTION_KEY`). One step of clock drift is accepted either way; **a code can't be used twice** (the last accepted time step is stored).
- **10 recovery codes**, shown once, stored as hashes, each usable once; new ones need the password.
- The MFA challenge is a separate token type: an access token can't be used as one, and the challenge can't call the API.
- Failed codes are **rate limited per user** (5 per 15 minutes): after that even the right code waits.
- Turning MFA off needs the password and a current code; the user gets an email.
- **Organizations can require MFA.** Members without it can call only `/auth/me`, MFA setup and password change (the API answers 403 with `X-Nexus-Action: mfa-setup`, and the app sends them to the setup page). The admin must turn it on for themselves first, so they can't lock themselves out. SSO-only accounts rely on the identity provider's MFA.

## Single sign-on (OpenID Connect)

Authorization code flow with PKCE, for Okta, Microsoft Entra ID, Google Workspace or any OIDC provider. One connection per organization, managed by org admins on the **Sign-in policy** page.

```mermaid
sequenceDiagram
    participant B as Browser
    participant A as NexusAI API
    participant R as Redis
    participant I as Identity provider
    B->>A: GET /auth/sso/{org}/start
    A->>R: state → (org, nonce, PKCE verifier), 10 min, single use
    A-->>B: 302 to IdP (state, nonce, code_challenge S256)
    B->>I: sign in
    I-->>B: 302 /auth/sso/callback?code&state
    B->>A: callback
    A->>R: GETDEL state
    A->>I: code + verifier + client secret → ID token
    A->>I: JWKS
    A-->>B: refresh cookie, 303 to /sso/complete
    B->>A: POST /auth/refresh → access token
```

Checks, in order:

| Threat | Defence |
|---|---|
| SSRF through the issuer URL | Issuer host must be on `NEXUS_SSO_ALLOWED_HOSTS`; the discovery document must name the same issuer; token and JWKS endpoints must be on the issuer's host; redirects aren't followed. The provider is checked when the connection is saved. |
| CSRF / login fixation | Random `state`, stored server-side in Redis with a TTL and deleted on first use. |
| Code interception | PKCE (S256); the verifier never leaves the server. |
| Forged or replayed ID tokens | Signature checked against the provider's JWKS (key chosen by `kid`), algorithm pinned to RS256/ES256 (never `none` or HMAC), `iss`, `aud`, `exp`, `iat` required, `nonce` must match. |
| Unverified or foreign emails | `email_verified` must be true and the domain must be one of the connection's domains. |
| Claiming another company's domain | Only domains of the organization's own **verified** org admins can be listed, and a domain can belong to one organization only. |
| Cross-tenant takeover | An existing account in another organization is never signed in. Emails are unique platform-wide. |
| Token in the URL | The callback sets the refresh cookie and redirects; the app gets its access token from `/auth/refresh`. |

Options: **auto-provision** (create accounts on first sign-in with a default role of employee or manager, or require an invite) and **require SSO** (turns off password sign-in and password reset for members; org admins keep their password as a break-glass account). SSO accounts have no password (`password_hash` is NULL).

The mock services include a small **OIDC provider** (discovery, authorize, token, JWKS, RS256 ID tokens, PKCE) so the whole flow runs in tests and locally without an account anywhere.

## Malware scanning

The worker scans every upload with **ClamAV** (clamd's `INSTREAM` over TCP) **before any parser touches it** (`NEXUS_MALWARE_SCANNER=clamav`; `docker compose --profile security up` runs ClamAV).

- Flagged files are **quarantined**: never parsed or indexed, stored bytes deleted (download returns 404, reprocessing is refused), document status `quarantined`, `document.quarantined` audited with the signature, `document.processed` event with status failed.
- If the scanner is unreachable the job is retried and then failed: the system **fails closed** and never parses an unscanned file.

## API

| Method | Path | Who |
|---|---|---|
| POST | `/auth/login` → tokens or `{mfa_required, mfa_token}`; `/auth/login/mfa` | public |
| POST | `/auth/verify-email`, `/auth/password/forgot`, `/auth/password/reset` | public (token or email) |
| POST | `/auth/verify-email/resend`, `/auth/password/change` | signed in |
| GET/POST | `/auth/mfa`, `/auth/mfa/setup`, `/auth/mfa/enable`, `/auth/mfa/disable`, `/auth/mfa/recovery-codes` | signed in |
| GET | `/auth/sso/lookup?email=`, `/auth/sso/{org}/start`, `/auth/sso/callback` | public |
| PATCH | `/organizations/current/security` (require MFA) | org admin |
| GET/PUT/DELETE | `/organizations/current/sso` | org admin |

Every change (verification, reset, password change, MFA on/off, recovery codes used or regenerated, failed MFA codes, SSO sign-ins and refusals, SSO settings, quarantines) is audited.

## Honest limits

- SSO and ClamAV were tested against the **mock** OIDC provider and a **fake clamd** that speaks the real protocol, not against Okta/Entra or a real ClamAV with virus definitions.
- Only OIDC; no SAML. No SCIM (users aren't deprovisioned automatically when removed from the provider; they keep working until an admin deactivates them, and SSO sign-in stops working).
- Domain ownership is approximated by verified admin emails, not DNS TXT records.
- No WebAuthn/passkeys; TOTP only. No "remember this device".
- In local Docker, the browser and the API reach the mock IdP through different host names; use the native dev setup, or map `mock-services` to `127.0.0.1` in your hosts file, to try SSO.

## Evidence

- `backend/tests/test_account_security.py` (16 tests), `backend/tests/test_malware_scanning.py` (3 tests), `frontend/src/test/security.test.tsx` (14 tests).
- A live run in Chromium (3 Dec 2026): an employee signed in through **Sign in with SSO** (login page → mock IdP → callback → app, account created on first sign-in as Employee); the admin set up MFA by scanning the QR code page, got 10 recovery codes, signed out and signed back in with password + authenticator code. See [`testing.md`](testing.md).
