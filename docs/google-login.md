# Google login

The fork adds a Google sign-in button alongside the password form in accounts
mode. It uses Google's OAuth 2.0 / OIDC flow with PKCE.

This is distinct from the upstream OIDC support (which is configured via
`OMNIGENT_OIDC_ISSUER`). The Google button is configured by four variables,
and setting them does not flip the server to OIDC mode.

## Requirements

- Server must be running in accounts mode (`resolve_auth_source()` returns
  `"accounts"`).
- All four required env vars must be set.
- `OMNIGENT_OIDC_ALLOWED_DOMAINS` must list at least one domain; an empty
  allowlist keeps the button hidden even when the other vars are set.

## Environment variables

| Variable | Required | Description |
|---|---|---|
| `OMNIGENT_OIDC_CLIENT_ID` | yes | Google OAuth client id |
| `OMNIGENT_OIDC_CLIENT_SECRET` | yes | Google OAuth client secret |
| `OMNIGENT_OIDC_REDIRECT_URI` | yes | OAuth redirect URI, e.g. `https://omnigent.example.com/auth/google/callback` |
| `OMNIGENT_OIDC_ALLOWED_DOMAINS` | yes | Comma-separated email domains allowed to sign in, e.g. `example.com,partner.com` |

If any variable is missing or blank the button is hidden
(`google_accounts_config()` returns `None`).

## Routes (under `/auth/`)

| Method | Path | Description |
|---|---|---|
| `GET` | `/google/status` | Whether Google login is configured |
| `GET` | `/google/start` | Start the Google OIDC flow |
| `GET` | `/google/callback` | OAuth callback; exchanges code for id_token |
| `POST` | `/google/bind` | Bind a Google identity to an existing account |
| `POST` | `/google/create` | Create a new account from a verified Google identity |
| `POST` | `/google/cancel` | Cancel a pending bind or create |

## Desktop native sign-in

Accounts mode supports the RFC 8252 native sign-in handoff
(`omnigent/server/native_signin.py`), so the desktop app can sign in with the
password form or with Continue with Google:

1. The app opens the system browser at `/auth/login` with a loopback (or
   allowlisted) redirect and a PKCE S256 challenge.
2. Accounts mode keeps these parameters in a short-lived `ap_native` cookie
   so either sign-in method can finish the handoff.
3. After sign-in the browser is redirected back with a one-time code.
4. The app exchanges the code and its PKCE verifier at
   `POST /auth/native-token`.

The code store, redirect checks and exchange rules are shared with the OIDC
mode.

## Implementation

| Path | Role |
|---|---|
| `omnigent/server/google_accounts.py` | Config, routes, JWT minting |
| `omnigent/server/native_signin.py` | Native sign-in: redirect checks, one-time code store, PKCE exchange |
| `omnigent/server/routes/accounts_auth.py` | `/auth/native-token` and the accounts-mode native handoff |
