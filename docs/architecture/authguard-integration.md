# AuthGuard integration

Flowgent uses AuthGuard **6.2.0**. The Go SDK is pinned to release commit `5d10a4a97fd9`. The Helm dependency is published at `oci://ghcr.io/wl4g/authguard-charts`. Its OCI manifest digest is `sha256:ae024157f2d83e2f118c055cea06d8631ad072d1989e11d9fcea06d28758d5aa`. Both Helm locks and both packaged dependencies are checked in.

| Mode | Server | Integration |
|---|---:|---:|
| Standalone | false | false |
| Bundled IAM | true | true |
| Shared IAM | false | true |

The two values are `authguard.server.enabled` and `authguard.integration.enabled`. Standalone is the default. The bundled overlay deploys AuthGuard and its registered Flowgent Application. The shared overlay enables the Flowgent integration against an operator-managed IAM. [Bundled values](../../deploy/helm/flowgent/values-bundled-iam.yaml) · [Shared values](../../deploy/helm/flowgent/values-shared-iam.yaml)

## Deployment

- Provide cert-manager, Gateway API, and an Envoy Gateway controller. Use the platform issuer with `global.pki.issuerRef`, or set `authguard.integration.pki.issuerRef` for Flowgent. In bundled mode the included AuthGuard CA can issue the Flowgent leaf certificates. Apply and wait for the chart-owned PKI resources before installing workloads when bootstrapping a new Gateway.
- Set the Application ID, HTTPS issuer, exact hostnames, and Gateway under `authguard.integration`. The bundled example uses `flowgent.wl4g.com`. Change its OIDC issuer, client callback, Application hosts and allowed return URIs together when using a different domain. Supply the canonical JWKS ConfigMap and enable the approved authentication providers in the environment's AuthGuard runtime configuration.
- Create the AuthN and AuthZ role Secrets with their own `env` payloads. AuthN receives its canonical signing key and provider credentials. AuthZ receives its policy API credential, canonical **public** key, scope HMAC, and re-signing **private** key. The Flowgent verifier Secret contains the paired Base64-encoded PEM **public** key and the scope HMAC. The business Pods mount the AuthZ CA when an opaque scope gRPC endpoint is configured.
- In shared IAM, have the operator publish the Application, OAuth client and policy bindings, and make the active SecurityPolicy select Flowgent's API HTTPRoute. For a cross-namespace SecurityPolicy, set `gateway.policyNamespace` so Flowgent creates the ReferenceGrant. The Gateway HTTPS listener must accept Flowgent's namespace. When separate-origin remote routes are required, configure the approved AuthGuard Web, AuthN and AuthZ backendRefs under `authguard.integration.remoteBackends` and arrange backend TLS trust and any cross-namespace Service grants with the operator.

## Request and session handling

The Go SDK validates the AuthZ re-signed Bearer token with `ForApplication`, binds the token principal to the signed scope, and verifies the scope for the HTTP method and path. Business policies use URNs such as `urn:iam:prod:flowgent:flowgent-api:api/v1/*/graphs/**`. The graph collection uses `GET /api/v1/{namespace}/graphs` so the `graphs` segment can serve as the AuthGuard row-filter key. Publish route policies and RoleBindings through the AuthGuard management API. Flowgent maps the effective URNs to its existing repository SQL scope, using bound parameters for row restrictions. Envoy sends public API traffic to the protected :9999 port. The :9990 listener is reserved for the trusted control plane. A protected A2A endpoint uses `/api/v1/<namespace>/a2a` and a dedicated `a2a` resource type. Its signed namespace also bounds the RPC payload.

The same Web image reads the integration flag from `/runtime-config.json`. In IAM mode it loads Access Management, Profile and the selected preference items from the business Gateway on demand. The host header remains mounted during remote navigation. With a same-origin issuer AuthGuard handles Authorization Code + S256 PKCE and sets the canonical HttpOnly cookie. For a distinct issuer, register an Authorization Code public client with `browser_session: false`, scopes `openid profile api`, and the exact `/authguard/oidc/callback` HTTPS URI on Flowgent. Flowgent keeps the resulting access token in memory and sends it to its Gateway and embedded remotes. The host uses the issuer's end-session endpoint when advertised and otherwise prompts for fresh authentication after discarding its session.

[中文](authguard-integration_ZH.md)
