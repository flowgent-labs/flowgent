package authz

import (
	"context"
	"crypto"
	"crypto/rand"
	"crypto/rsa"
	"crypto/sha256"
	"crypto/x509"
	"encoding/base64"
	"encoding/json"
	"encoding/pem"
	"net/http"
	"net/http/httptest"
	"sync"
	"testing"
	"time"

	guardmodel "authguard/sdk/golang/pkg/sdk/authz/model"
	guardutil "authguard/sdk/golang/pkg/sdk/authz/util"

	"github.com/flowgent-labs/flowgent/config/pkg/config"
	"github.com/flowgent-labs/flowgent/model/pkg/entities"
	"github.com/flowgent-labs/flowgent/storage/pkg"
	flowstore "github.com/flowgent-labs/flowgent/storage/pkg/agentgraph"
)

const testSigningKey = "0123456789abcdef0123456789abcdef"

func TestDisabledAdapterUsesDummyScope(t *testing.T) {
	adapter, err := NewAdapter(config.AuthGuardAdapterConfig{})
	if err != nil {
		t.Fatal(err)
	}
	adapter.Middleware(scopeRecorder(t, "1=1", nil)).ServeHTTP(httptest.NewRecorder(), httptest.NewRequest(http.MethodGet, "/", nil))
}

func TestAdapterCompilesNamespaceScope(t *testing.T) {
	configureTestGateway(t)
	adapter, err := NewAdapter(config.AuthGuardAdapterConfig{Enabled: true, ApplicationID: "flowgent", Tenant: "example-corp"})
	if err != nil {
		t.Fatal(err)
	}
	accessContext := newTestAccessContext(
		"github:alice", ActionRead,
		"urn:iam:prod:flowgent:flowgent-api:api/v1/security-fixer/graph/demo",
		[]string{"urn:iam:prod:flowgent:flowgent-api:api/v1/security-fixer/**"},
		nil, 7, time.Minute,
	)
	encodedContext, err := guardutil.EncodeAccessContext(accessContext)
	if err != nil {
		t.Fatal(err)
	}
	encoded, err := guardutil.SignEncodedAccessContext(encodedContext, testSigningKey)
	if err != nil {
		t.Fatal(err)
	}
	req := httptest.NewRequest(http.MethodGet, "/api/v1/security-fixer/graph/demo", nil)
	req.Header.Set(guardutil.AccessContextHeader, encoded)
	req.Header.Set("Authorization", testGatewayAuthorization(t, "flowgent"))
	recorder := httptest.NewRecorder()
	adapter.Middleware(scopeRecorder(t, `"namespace_id" = ?`, []any{"security-fixer"})).ServeHTTP(recorder, req)
	if recorder.Code != http.StatusOK {
		t.Fatalf("status = %d, body = %s", recorder.Code, recorder.Body.String())
	}
	req.Header.Set("Authorization", testGatewayAuthorization(t, "other-application"))
	rejected := httptest.NewRecorder()
	adapter.Middleware(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {
		t.Fatal("wrong AuthGuard audience reached protected handler")
	})).ServeHTTP(rejected, req)
	if rejected.Code != http.StatusUnauthorized {
		t.Fatalf("wrong audience returned status %d", rejected.Code)
	}

}

func TestAdapterCompilesExactRepositoryResourceScope(t *testing.T) {
	configureTestGateway(t)
	adapter, err := NewAdapter(config.AuthGuardAdapterConfig{Enabled: true, ApplicationID: "flowgent", Tenant: "example-corp"})
	if err != nil {
		t.Fatal(err)
	}
	accessContext := newTestAccessContext(
		"github:alice", ActionRead,
		"urn:iam:prod:flowgent:flowgent-api:api/v1/security-fixer/agent-graphs/graph-a",
		[]string{"urn:iam:prod:flowgent:flowgent-api:api/v1/security-fixer/agent-graphs/graph-a/**"},
		nil, 8, time.Minute,
	)
	encoded, err := guardutil.SignAccessContext(accessContext, testSigningKey)
	if err != nil {
		t.Fatal(err)
	}
	req := httptest.NewRequest(http.MethodGet, "/api/v1/security-fixer/agent-graphs/graph-a", nil)
	req.Header.Set(guardutil.AccessContextHeader, encoded)
	req.Header.Set("Authorization", testGatewayAuthorization(t, "flowgent"))
	recorder := httptest.NewRecorder()
	adapter.Middleware(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		scope := storage.FlowgentSqlScopeForResources(r.Context(), storage.ResourcePath(
			storage.LiteralResource("agent-graphs"),
			storage.ColumnResource(`"agent_graph_name"`),
		))
		if scope.Where != `"namespace_id" = ? AND "agent_graph_name" = ?` {
			t.Fatalf("where = %q", scope.Where)
		}
		if len(scope.Args) != 2 || scope.Args[0] != "security-fixer" || scope.Args[1] != "graph-a" {
			t.Fatalf("args = %#v", scope.Args)
		}
		w.WriteHeader(http.StatusOK)
	})).ServeHTTP(recorder, req)
	if recorder.Code != http.StatusOK {
		t.Fatalf("status = %d, body = %s", recorder.Code, recorder.Body.String())
	}
}

func TestAdapterRepositoryResourceMismatchFailsClosed(t *testing.T) {
	configureTestGateway(t)
	adapter, err := NewAdapter(config.AuthGuardAdapterConfig{Enabled: true, ApplicationID: "flowgent", Tenant: "example-corp"})
	if err != nil {
		t.Fatal(err)
	}
	accessContext := newTestAccessContext(
		"github:alice", ActionRead,
		"urn:iam:prod:flowgent:flowgent-api:api/v1/security-fixer/agent-graphs/graph-a",
		[]string{"urn:iam:prod:flowgent:flowgent-api:api/v1/security-fixer/agent-graphs/graph-a/**"},
		nil, 9, time.Minute,
	)
	encoded, err := guardutil.SignAccessContext(accessContext, testSigningKey)
	if err != nil {
		t.Fatal(err)
	}
	req := httptest.NewRequest(http.MethodGet, "/api/v1/security-fixer/agent-graphs/graph-a", nil)
	req.Header.Set(guardutil.AccessContextHeader, encoded)
	req.Header.Set("Authorization", testGatewayAuthorization(t, "flowgent"))
	recorder := httptest.NewRecorder()
	adapter.Middleware(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		scope := storage.FlowgentSqlScopeForResources(r.Context(), storage.ResourcePath(
			storage.LiteralResource("agents"),
			storage.ColumnResource(`"name"`),
		))
		if scope.Where != "0=1" || len(scope.Args) != 0 {
			t.Fatalf("mismatched resource scope = %#v", scope)
		}
		w.WriteHeader(http.StatusOK)
	})).ServeHTTP(recorder, req)
	if recorder.Code != http.StatusOK {
		t.Fatalf("status = %d, body = %s", recorder.Code, recorder.Body.String())
	}
}

func TestAdapterRepositoryScopeFiltersDeniedResource(t *testing.T) {
	db := storage.NewSQLiteConn(context.Background(), t.TempDir())
	t.Cleanup(func() { _ = db.Close() })
	repository := flowstore.NewAgentGraphSQLiteStore(db)
	for _, graphID := range []string{"graph-a", "graph-b"} {
		spec := &entities.AgentGraph{Name: graphID, BaseEntity: entities.BaseEntity{ID: graphID, Namespace: "security-fixer"}}
		if err := repository.CreateSpec(context.Background(), spec, "fixture", "authz fixture"); err != nil {
			t.Fatalf("create %s: %v", graphID, err)
		}
	}

	configureTestGateway(t)
	adapter, err := NewAdapter(config.AuthGuardAdapterConfig{Enabled: true, ApplicationID: "flowgent", Tenant: "example-corp"})
	if err != nil {
		t.Fatal(err)
	}
	accessContext := newTestAccessContext(
		"github:alice", ActionRead,
		"urn:iam:prod:flowgent:flowgent-api:api/v1/security-fixer/graphs",
		[]string{"urn:iam:prod:flowgent:flowgent-api:api/v1/security-fixer/**"},
		[]string{"urn:iam:prod:flowgent:flowgent-api:api/v1/security-fixer/graphs/graph-b/**"},
		10, time.Minute,
	)
	encoded, err := guardutil.SignAccessContext(accessContext, testSigningKey)
	if err != nil {
		t.Fatal(err)
	}
	req := httptest.NewRequest(http.MethodGet, "/api/v1/security-fixer/graphs", nil)
	req.Header.Set(guardutil.AccessContextHeader, encoded)
	req.Header.Set("Authorization", testGatewayAuthorization(t, "flowgent"))
	recorder := httptest.NewRecorder()
	adapter.Middleware(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		page, err := repository.Select(r.Context(), "security-fixer", entities.PageRequest{Page: 1, Size: 20})
		if err != nil {
			t.Fatal(err)
		}
		if page.TotalCount != 1 || len(page.Items) != 1 || page.Items[0].AgentGraphName != "graph-a" || page.Items[0].AgentGraphID == "graph-a" {
			t.Fatalf("visible graphs = %#v", page.Items)
		}
		w.WriteHeader(http.StatusOK)
	})).ServeHTTP(recorder, req)
	if recorder.Code != http.StatusOK {
		t.Fatalf("status = %d, body = %s", recorder.Code, recorder.Body.String())
	}
}

func TestEnabledAdapterRejectsMissingContext(t *testing.T) {
	configureTestGateway(t)
	adapter, err := NewAdapter(config.AuthGuardAdapterConfig{Enabled: true, ApplicationID: "flowgent", Tenant: "example-corp"})
	if err != nil {
		t.Fatal(err)
	}
	recorder := httptest.NewRecorder()
	adapter.Middleware(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {
		t.Fatal("missing AuthGuard context reached protected handler")
	})).ServeHTTP(recorder, httptest.NewRequest(http.MethodGet, "/api/v1/security-fixer/graphs", nil))
	if recorder.Code != http.StatusUnauthorized {
		t.Fatalf("status = %d, want %d", recorder.Code, http.StatusUnauthorized)
	}
}

func TestAdapterRejectsActionMismatch(t *testing.T) {
	configureTestGateway(t)
	adapter, err := NewAdapter(config.AuthGuardAdapterConfig{Enabled: true, ApplicationID: "flowgent", Tenant: "example-corp"})
	if err != nil {
		t.Fatal(err)
	}
	accessContext := newTestAccessContext(
		"github:alice", ActionRead,
		"urn:iam:prod:flowgent:flowgent-api:api/v1/security-fixer/agent-graphs/demo",
		[]string{"urn:iam:prod:flowgent:flowgent-api:api/v1/security-fixer/**"},
		nil, 7, time.Minute,
	)
	encoded, err := guardutil.SignAccessContext(accessContext, testSigningKey)
	if err != nil {
		t.Fatal(err)
	}
	req := httptest.NewRequest(http.MethodDelete, "/api/v1/security-fixer/agent-graphs/demo", nil)
	req.Header.Set(guardutil.AccessContextHeader, encoded)
	req.Header.Set("Authorization", testGatewayAuthorization(t, "flowgent"))
	recorder := httptest.NewRecorder()
	adapter.Middleware(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {
		t.Fatal("action mismatch reached protected handler")
	})).ServeHTTP(recorder, req)
	if recorder.Code != http.StatusForbidden {
		t.Fatalf("status = %d, want %d", recorder.Code, http.StatusForbidden)
	}
}

func TestInternalMiddlewareUsesDummySDKScope(t *testing.T) {
	adapter, err := NewAdapter(config.AuthGuardAdapterConfig{})
	if err != nil {
		t.Fatal(err)
	}
	adapter.InternalMiddleware(scopeRecorder(t, "1=1", nil)).ServeHTTP(
		httptest.NewRecorder(), httptest.NewRequest(http.MethodPost, "/api/v1/security-fixer/graph-runs", nil),
	)
}

func TestAdapterRejectsInvalidContext(t *testing.T) {
	configureTestGateway(t)
	adapter, err := NewAdapter(config.AuthGuardAdapterConfig{Enabled: true, ApplicationID: "flowgent", Tenant: "example-corp"})
	if err != nil {
		t.Fatal(err)
	}
	req := httptest.NewRequest(http.MethodGet, "/", nil)
	req.Header.Set(guardutil.AccessContextHeader, "invalid")
	recorder := httptest.NewRecorder()
	adapter.Middleware(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {
		t.Fatal("invalid context reached handler")
	})).ServeHTTP(recorder, req)
	if recorder.Code != http.StatusUnauthorized {
		t.Fatalf("status = %d, want %d", recorder.Code, http.StatusUnauthorized)
	}
}

var testGatewayKey = sync.OnceValues(func() (*rsa.PrivateKey, error) {
	return rsa.GenerateKey(rand.Reader, 2048)
})

func configureTestGateway(t *testing.T) {
	t.Helper()
	key, err := testGatewayKey()
	if err != nil {
		t.Fatal(err)
	}
	der, err := x509.MarshalPKIXPublicKey(&key.PublicKey)
	if err != nil {
		t.Fatal(err)
	}
	publicKey := pem.EncodeToMemory(&pem.Block{Type: "PUBLIC KEY", Bytes: der})
	t.Setenv("AUTHGUARD__SDK__AUTHZ__TOKEN_PUBLIC_KEY_BASE64", base64.StdEncoding.EncodeToString(publicKey))
	t.Setenv("AUTHGUARD__AUTHZ__SCOPE_DELIVERY__DIRECT_CONTEXT_HMAC_KEY", testSigningKey)
}

func testGatewayAuthorization(t *testing.T, audience string) string {
	t.Helper()
	claims, err := json.Marshal(map[string]any{
		"iss": "authguard-authz", "aud": audience, "sub": "github:alice",
		"principal_id": "github:alice", "authguardOrigin": true, "exp": time.Now().Add(time.Minute).Unix(),
	})
	if err != nil {
		t.Fatal(err)
	}
	encode := base64.RawURLEncoding.EncodeToString
	body := encode([]byte(`{"alg":"RS256"}`)) + "." + encode(claims)
	digest := sha256.Sum256([]byte(body))
	key, err := testGatewayKey()
	if err != nil {
		t.Fatal(err)
	}
	sig, err := rsa.SignPKCS1v15(rand.Reader, key, crypto.SHA256, digest[:])
	if err != nil {
		t.Fatal(err)
	}
	return "Bearer " + body + "." + encode(sig)
}

func newTestAccessContext(principal, action, resource string, allow, deny []string, revision uint64, ttl time.Duration) guardmodel.AccessContext {
	policies := make([]guardmodel.PolicyAccessRecord, 0, len(allow))
	for _, urn := range allow {
		policies = append(policies, guardmodel.PolicyAccessRecord{URN: urn, Scope: action})
	}
	return guardmodel.NewAccessContext(principal, action, resource, allow, deny, revision, ttl, policies...)
}

func scopeRecorder(t *testing.T, wantWhere string, wantArgs []any) http.Handler {
	t.Helper()
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		scope := storage.FlowgentSqlScopeFromContext(r.Context())
		if scope.Where != wantWhere {
			t.Fatalf("where = %q, want %q", scope.Where, wantWhere)
		}
		if len(scope.Args) != len(wantArgs) {
			t.Fatalf("args = %#v, want %#v", scope.Args, wantArgs)
		}
		for i := range wantArgs {
			if scope.Args[i] != wantArgs[i] {
				t.Fatalf("args[%d] = %#v, want %#v", i, scope.Args[i], wantArgs[i])
			}
		}
		w.WriteHeader(http.StatusOK)
	})
}
