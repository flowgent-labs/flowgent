# AuthGuard Integration Boundary

Flowgent does not implement authentication, identity federation, sessions,
roles, policies, API keys, or authorization decisions. Those responsibilities
belong to AuthGuard and its Envoy Gateway integration.

The Flowgent API uses the official `authguard/sdk/golang` module, pinned to the
v4.0.0 source commit `58ab8f4b5d17`. The SDK sources are identical in v4.0.2.
`AuthguardAuthzClient.ForApplication("flowgent")` validates the gateway's
RS256 re-signed token, backend audience and Principal before accepting its signed context. Flowgent calls `CurrentScopeForAction` for
the HTTP operation, preventing a READ context from being reused for an update
or delete. The adapter compiles AuthGuard grants
for `urn:iam:prod:global:flowgent:<tenant>:namespace/<namespace>/**` into a
`FlowgentSqlScope` that embeds the official `model.SqlScope`; repositories
append it to business queries. Each repository declares its concrete resource
path (for example `graphs/{agent_graph_id}` or
`runs/{graph_run_id}/node-runs/{node_run_id}`). The signed request `resource_urn`
selects the matching mapping before the SDK compiles allow and deny grants, so
aliases that share a table cannot authorize one another. Reads, updates, and
deletes include the compiled predicate; creates and upserts validate the
candidate row inside a query or transaction. When the
Helm integration is disabled, `FlowgentSqlScope` is a no-op so Flowgent has no
mandatory runtime dependency on AuthGuard.

The API Service is `ClusterIP` by default. Public clients must enter through the
AuthGuard-managed gateway and the protected `:9999` listener; missing, invalid,
expired, action-mismatched, or conflicting AuthGuard context always fails
closed. Controller, JM, TM, Sandbox, and Notifier use a separate `:9990`
control-plane listener with a dummy SDK scope. That listener implements no
Flowgent authentication and must never be attached to a public Gateway.

When AuthGuard and Flowgent run in different namespaces, the Flowgent namespace
MUST explicitly grant the AuthGuard `SecurityPolicy` permission to target its
protected `HTTPRoute` through a Gateway API `ReferenceGrant`. The E2E topology
installs AuthGuard as a separate release in
`e2e-flowgent-authguard-system`, synchronizes only the adapter secret into the
Flowgent namespace, and keeps the same-origin Hosted Login and account-security
routes behind the gateway. The production chart can instead own the optional
AuthGuard dependency through `authguard-middleware.enabled`.

LDAP discovery, GitHub login, hosted login, principal lifecycle, roles,
policies, and audit decisions are configured and operated in AuthGuard. The
Flowgent Helm chart only controls whether the AuthGuard dependency is deployed
and supplies the adapter resource mapping and SDK signing-key environment.

The locked middleware dependency is `authguard-charts` 4.0.2 from
`oci://ghcr.io/wl4g`. Metadata uses the v2 `bizApp`, `federation`, and typed
`standalone` capabilities. User ceremonies establish an AS session; business
tokens and the canonical browser cookie are issued only through native
Authorization Code + S256 PKCE. The local E2E registers the `flowgent` public
client at its localhost Gateway origin; production registration must use the
real HTTPS issuer `https://flowgent.wl4g.com` and its exact callback URI.

AuthGuard 4.0.2 uses a shared root `applications` map and snake_case runtime
configuration. Role-specific `env` bundles are selected by
`secrets.kubernetes.authnSecretName` and `authzSecretName`. AuthN owns canonical
signing and login credentials; AuthZ owns the API key, scope HMAC, discovery
credentials and `authn.resign` private key. Business Pods receive only the scope
HMAC and `AUTHGUARD__SDK__AUTHZ__TOKEN_PUBLIC_KEY_BASE64` public verifier key.

For an AuthGuard deployment, enable `application.tls.enabled` and set the shared
`global.pki.issuerRef` (a ClusterIssuer across namespaces). Flowgent owns separate
API and Web Certificates, HTTPS listeners, CA mounts and BackendTLSPolicies.
Application HTTPRoutes select `https`; the Gateway's HTTP listener issues 308
redirects. Both the Gateway and Web verify their backend's CA and DNS SAN;
ext_authz uses TLS without application mTLS. Prepare chart-owned certificates
and wait for readiness before Helm starts workloads or Envoy certgen. Reuse a
platform cert-manager controller (`certmanager.enabled=false`); the isolated E2E
installs the prerequisite only when none exists. File-loading workloads must be
rolled after certificate renewal, with overlapping CA trust during rotation.
The ordinary disabled-integration defaults retain their existing HTTP behavior.

The E2E password account uses an administrator invitation and password/TOTP
activation. Public registration is disabled, with no Turnstile or SMTP fixtures.
Credentials and the enrolled factor remain in the namespace-local acceptance
Secret; passwords and private keys are never printed or committed.

The React host loads the ESM remote `/auth/assets/authguard-remoteEntry.js` on
that same Gateway origin. Both the business sidebar and profile dropdown enter
`/access-management/*`; the host header remains mounted and the remote owns the
management sidebar. The three independent profile imports synchronize all seven
remote locales and light/dark/system preferences. Business copy currently has
English/Chinese resources and falls back to English for the other locales.
Return navigation restores the previous business URL, with `/dashboard` as the
direct-link fallback. Remote failures preserve a return action. Management API
requests use the Chart's `/auth/management/api/*` route and the remote's explicit
credential contract; the host never copies the shared service token into a
bundle or browser storage. The account-security page uses the user's session.


The OCI chart manifest is
`sha256:e0e27b2c04c2572329a55718782f7752dac4b3a7d1dab87138a3f28972bf3e4d`;
the vendored tgz SHA-256 is
`4b3ddd643038f16f73a8434c84f4d4b2e03f5018dac759c1b0a5e7a34dcf6c85`, matching
the upstream v4.0.2 GitHub Release asset.

[中文](authguard-integration_ZH.md)
