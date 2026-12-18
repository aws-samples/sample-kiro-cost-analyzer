# Kiro Cost Analyzer — Frontend

React + Cloudscape SPA for Kiro usage and cost analytics. Built with Vite,
internationalized with `react-i18next` (English and Brazilian Portuguese).

## Prerequisites

- Node.js 18+
- A deployed backend (`make deploy-infra`), or `sam local start-api` for local
  work against the handlers

## Configuration

**The production build takes no configuration.** The SPA and the API are served
from the same CloudFront distribution, so `src/api/client.ts` always calls
`/api/*` on its own origin, and sign-in is driven entirely by the backend
(`GET /api/auth/login`). There is no Cognito domain, user pool id or client id
in the build. `make deploy-frontend` writes a single line to
`.env.production`:

```
VITE_API_URL=/api
```

For local work, copy the example file:

```bash
cp .env.example .env.local
```

| Variable | Scope | Description |
|---|---|---|
| `VITE_API_URL` | dev server only | The address the Vite dev server proxies `/api/*` to. Defaults to `http://localhost:3001` when unset; set it to `http://localhost:3000` to work against `sam local start-api`. |

To read the deployed stack's outputs:

```bash
aws cloudformation describe-stacks --stack-name kiro-cost-analyzer \
  --query "Stacks[0].Outputs" --output table
```

## Local development

```bash
npm install
npm run dev
```

The dev server starts on `http://localhost:5173` and proxies `/api/*` to the
target above (see `vite.config.ts`).

> Sign-in cannot complete against `localhost`: the session cookie is `Secure`,
> and the Cognito app client's only registered callback URL is
> `${AppBaseUrl}/api/auth/callback` on the deployed CloudFront domain. To work
> on authenticated pages locally, proxy to a deployed API and reuse its session
> cookie, or stub `GET /api/me`.

## Build

```bash
npm run build
```

`npm run build` runs `../scripts/check-locales.ts` before `tsc -b`, so a build
fails if `src/locales/en.json` and `src/locales/pt-BR.json` have divergent key
sets, an empty value, or unsorted keys. Static files land in `dist/` and are
hosted on S3 behind CloudFront.

## Tests

```bash
npm run test
```

## Authentication

Users sign in with AWS IAM Identity Center, federated into the Cognito user pool
over SAML 2.0. **The frontend holds no credential and never sees a token.**

1. With no session, the app renders `LoginPage` — a single sign-in button, no
   credential fields.
2. `login()` calls `GET /api/auth/login` and navigates to the returned
   `authorizeUrl` (the Cognito hosted UI with `identity_provider` preset, so no
   provider picker is shown).
3. The user authenticates against Identity Center. Cognito validates the SAML
   assertion and redirects to `GET /api/auth/callback`.
4. The backend exchanges the authorization code **server-side** with the app
   client secret, resolves the caller's Identity Center user id and group
   membership, and sets two cookies: `kca_session` (`HttpOnly`, `Secure`,
   `SameSite=Lax` — unreachable from page JavaScript) and `kca_csrf`
   (script-readable).
5. `AuthProvider` establishes the session by calling `GET /api/me`, which
   returns `{userId, displayName, scope, groups}`. Nothing is written to
   `localStorage` or `sessionStorage`.
6. `src/api/client.ts` sends every request with `credentials: 'same-origin'` and
   echoes `kca_csrf` in an `X-CSRF-Token` header on `POST`, `PUT`, `PATCH` and
   `DELETE`. A `401` clears local state and returns the user to the sign-in
   route.
7. `logout()` posts to `/api/auth/logout`, which deletes the server-side session
   record and expires both cookies, then redirects through the Cognito logout
   endpoint.

Administrator-only views are gated on `scope === 'global'`, which the backend
grants only to members of the Identity Center group configured as
`AdminGroupId`. See [`docs/security.md`](../docs/security.md) and
[`docs/architecture.md`](../docs/architecture.md#authentication-and-session-flow).
