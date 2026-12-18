# Security

> Back to [README](../README.md)

This sample applies defense-in-depth controls aligned with a STRIDE threat model. The controls below are implemented in `template.yaml` and the sample code.

| Control | Implementation |
|---|---|
| Authentication | AWS IAM Identity Center federated into the Cognito user pool over SAML 2.0 (`IdcSamlProvider`). The pool provisions, stores and validates no password, and exposes no sign-up or password-reset flow. |
| Authorization code exchange | `AuthFunction` runs the hosted-UI authorization code flow server-side with the app client secret (`GenerateSecret: true`), PKCE `S256`, and a single-use `state` consumed by a conditional `DeleteItem`. No Cognito ID, access or refresh token reaches the browser. |
| Session transport | Opaque 32-byte session id in the `kca_session` cookie — `HttpOnly`, `Secure`, `SameSite=Lax`, `Path=/`. Its authority is the `SESSION#{sessionId}` record in `AnalyticsTable`, so sign-out revokes it server-side instead of waiting for a token to expire. Sessions carry an 8-hour TTL. |
| Request authorization | `SessionAuthorizerFunction`, an API Gateway REQUEST Lambda authorizer over the `Cookie` header, is the API's default authorizer; only the `/api/auth/*` routes are unauthenticated. It denies — rather than allowing with an empty context — whenever it cannot establish the caller. `ReauthorizeEvery: 60` bounds how long a revoked session stays cached. |
| User-scoping | The authorizer reports the caller's Identity Center user id, which *is* the `USER#{userId}` partition key — there is no identity translation step. `scope: global` is granted if and only if the caller is a member of the `AdminGroupId` Identity Store group; every other caller gets `scope: self` and reads only its own partition. Unresolvable group membership degrades to `self`, never to `global`. |
| CSRF | Double-submit. `AuthFunction` issues a script-readable `kca_csrf` cookie, the SPA echoes it in `X-CSRF-Token`, and `backend/handler.py` compares it against the session record on every non-`GET` — independent of `SameSite` being honoured. |
| Same-origin API | API Gateway is a second CloudFront origin behind the `/api/*` cache behaviour (managed `CachingDisabled` + `AllViewerExceptHostHeader`). Browser traffic is first-party, so the stack configures no CORS policy at all. |
| CSP | Content-Security-Policy with `connect-src 'self'`, HSTS, X-Frame-Options: DENY via CloudFront |
| Secrets | Git PATs (GitHub and GitLab) in SSM SecureString (KMS), never exposed in API responses. The app client secret is read by `AuthFunction` via `cognito-idp:DescribeUserPoolClient` and never emitted into the frontend build. |
| Encryption | S3 AES-256 at rest. All AWS-managed connections use TLS in transit. The agent-to-GitLab connection follows the scheme configured for the GitLab instance (`https` recommended; `http` supported for a self-hosted instance served over plain HTTP per Requirement 10.3). Certificate verification is always enabled when `https` is used, with no opt-out — see [TLS certificate trust](deploy.md#tls-certificate-trust). The agent-to-GitHub connection is always `https`, with certificate verification always enabled. |

## Why Cognito is still in the stack

Cognito is **not** a second user directory. After the move to Identity Center
federation it does exactly one job: validating the signed SAML assertion that
IAM Identity Center issues, so this sample does not hand-write XML
canonicalization and signature verification. Read it as the SAML service
provider and nothing more.

Concretely, the deployed user pool has:

- no password anybody uses — the password policy in `template.yaml` exists only
  because `AWS::Cognito::UserPool` requires one, and `ExplicitAuthFlows` is
  reduced to `ALLOW_REFRESH_TOKEN_AUTH`, so there is no SRP or username/password
  flow to attempt;
- no sign-up, no password reset, and no new-password flow;
- no user pool group — administrator status comes from Identity Center group
  membership (`AdminGroupId`), not from Cognito;
- no administrator-maintained attribute linking a KCA account to a Kiro
  identity, and no Cognito administrative permission on the backend role.

Provisioning and deprovisioning therefore happen in exactly one place. Disabling
a user in Identity Center, or unassigning them from the SAML application, stops
them obtaining a new session with no change on the KCA side — and the existing
session dies at its TTL, or sooner if it is revoked.

## Resolved finding — source-bucket reconfiguration feature removed

`template.yaml`'s `ValidateSourceBucket` IAM statement, which granted `s3:ListBucket` on `Resource: "arn:aws:s3:::*"` so `PUT /api/config/bucket` could validate an admin-supplied bucket name via `HeadBucket`, has been removed. The Settings page's bucket/prefix/prompts-prefix fields are now read-only, and `PUT /api/config/bucket`/`PUT /api/config/prompts-prefix` no longer exist. Changing the source bucket, source prefix, or prompts prefix after initial deployment now requires a redeploy with updated `SourceBucketName`, `SourcePrefix`, and `PromptsPrefix` template parameters (all three are required parameters — see `docs/deploy.md`).

## Threat model

The STRIDE threat model and its mitigations are tracked in the relevant specs under `.kiro/specs/` — for example [`idc-federated-authentication`](../.kiro/specs/idc-federated-authentication/design.md) (the authentication controls above, with the correctness properties the scope and session code are tested against), [`custom-auth-cloudfront`](../.kiro/specs/custom-auth-cloudfront/design.md), [`remove-prompt-content-visibility`](../.kiro/specs/remove-prompt-content-visibility/design.md), and [`user-tombstoning`](../.kiro/specs/user-tombstoning/design.md).

## Reporting a vulnerability

See [SECURITY.md](../SECURITY.md). Do **not** open a public GitHub issue for security findings.
