// Package authz adapts AuthGuard's verified request context to Flowgent's
// business repositories. Authentication and policy evaluation remain entirely
// inside AuthGuard.
package authz

import (
	"context"
	"fmt"
	"net/http"
	"strings"

	guardauthz "authguard/sdk/golang/pkg/sdk/authz"
	guardaccess "authguard/sdk/golang/pkg/sdk/authz/access"
	guardfilter "authguard/sdk/golang/pkg/sdk/authz/filter"
	guardmodel "authguard/sdk/golang/pkg/sdk/authz/model"
	guardutil "authguard/sdk/golang/pkg/sdk/authz/util"

	"github.com/flowgent-labs/flowgent/config/pkg/config"
	"github.com/flowgent-labs/flowgent/storage/pkg"
)

const internalActor = "flowgent-system"

const (
	ActionRead    = "flowgent.api.read"
	ActionOperate = "flowgent.api.operate"
	ActionDelete  = "flowgent.api.delete"
)

// Adapter validates the signed context delivered by AuthGuard and translates
// its grants into the storage-owned FlowgentSqlScope boundary.
type Adapter struct {
	enabled   bool
	filter    guardfilter.AccessFilter
	mapping   guardmodel.ResourceSQLMapping
	partition string
}

func NewAdapter(cfg config.AuthGuardAdapterConfig) (*Adapter, error) {
	adapter := &Adapter{enabled: cfg.Enabled}
	if !cfg.Enabled {
		return adapter, nil
	}

	partition := defaultValue(cfg.Partition, "prod")
	service := defaultValue(cfg.Service, "flowgent")
	region := defaultValue(cfg.Region, "global")
	tenant := strings.TrimSpace(cfg.Tenant)
	if tenant == "" {
		return nil, fmt.Errorf("authguard_adapter.tenant is required when the adapter is enabled")
	}

	applicationID := strings.TrimSpace(cfg.ApplicationID)
	if applicationID == "" {
		return nil, fmt.Errorf("authguard_adapter.application_id is required when the adapter is enabled")
	}
	client, err := guardauthz.NewAuthguardAuthzClientFromEnv()
	if err != nil {
		return nil, fmt.Errorf("configure AuthGuard access-context resolver: %w", err)
	}
	if _, err := client.ForApplication(applicationID); err != nil {
		_ = client.Close()
		return nil, fmt.Errorf("configure AuthGuard gateway token verifier: %w", err)
	}
	adapter.filter = client.ForAccessFilter()
	adapter.partition = partition
	adapter.mapping = guardmodel.ResourceSQLMapping{
		Service: guardmodel.ConstSegment(service),
		Region:  guardmodel.ConstSegment(region),
		Tenant:  guardmodel.ConstSegment(tenant),
		Path: []guardmodel.PathMap{
			guardmodel.LiteralPath("api"),
			guardmodel.LiteralPath("v1"),
			guardmodel.ColumnPath(`"namespace_id"`),
		},
	}
	return adapter, nil
}

// Middleware protects a business HTTP surface using the same fail-closed,
// action-bound SQL-scope graph as AuthGuard's official Go SQLx integration.
// Development deployments remain open only when the adapter is disabled.
func (a *Adapter) Middleware(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		ctx := storage.WithFlowgentSqlScope(r.Context(), storage.DummyFlowgentSqlScope())
		if !a.enabled || r.URL.Path == "/_/healthz" {
			next.ServeHTTP(w, r.WithContext(ctx))
			return
		}

		resolved, authenticated, err := a.filter.Enter(ctx, guardfilter.HeaderFunc(r.Header.Get))
		if err != nil {
			http.Error(w, http.StatusText(http.StatusUnauthorized), http.StatusUnauthorized)
			return
		}
		if !authenticated {
			http.Error(w, http.StatusText(http.StatusUnauthorized), http.StatusUnauthorized)
			return
		}

		action, ok := actionForMethod(r.Method)
		if !ok {
			http.Error(w, http.StatusText(http.StatusMethodNotAllowed), http.StatusMethodNotAllowed)
			return
		}
		requestAccess, _ := guardaccess.RequestAccess(resolved)
		requestResource, err := guardutil.ParseURNPattern(requestAccess.ResourceURN)
		if err != nil || requestResource.Partition != a.partition ||
			requestResource.Service != a.mapping.Service.Value ||
			len(requestResource.Path) < len(a.mapping.Path) ||
			requestResource.Path[0] != "api" || requestResource.Path[1] != "v1" ||
			"/"+strings.Join(requestResource.Path, "/") != r.URL.EscapedPath() ||
			(requestAccess.Action != action && !strings.HasPrefix(requestAccess.Action, action+".")) {
			http.Error(w, http.StatusText(http.StatusForbidden), http.StatusForbidden)
			return
		}

		// Preserve the SDK's signed row restrictions when compiling Flowgent's
		// route-relative repository mappings.
		grants := requestAccess.Grants
		grants.AllowResourceURNs = nil
		for _, policy := range grants.Policies {
			allowed, err := guardutil.ParseURNPattern(policy.URN)
			if err != nil {
				http.Error(w, http.StatusText(http.StatusForbidden), http.StatusForbidden)
				return
			}
			if policy.Scope != requestAccess.Action || (policy.Method != "" && policy.Method != r.Method) ||
				allowed.Partition != a.partition || allowed.Service != requestResource.Service ||
				allowed.ResourceType != requestResource.ResourceType ||
				!matchesConstraint(policy.RowConstraints, "tenant_id", a.mapping.Tenant.Value) ||
				!matchesConstraint(policy.RowConstraints, "region", a.mapping.Region.Value) ||
				!matchesConstraint(policy.RowConstraints, "project_id", "") {
				continue
			}
			grants.AllowResourceURNs = append(grants.AllowResourceURNs, policy.URN)
		}
		if len(grants.AllowResourceURNs) == 0 {
			http.Error(w, http.StatusText(http.StatusForbidden), http.StatusForbidden)
			return
		}
		requestAccess.Grants = grants

		// Non-repository handlers still receive the concrete namespace bound
		// into this request. Row-aware repositories compile their own path.
		namespaceScope := guardmodel.SqlScope{Where: `"namespace_id" = ?`, Args: []any{requestResource.Path[2]}}
		resolved = storage.WithFlowgentSqlScope(resolved, storage.NewFlowgentSqlScope(namespaceScope))
		resolved = storage.WithFlowgentSqlScopeResolver(resolved, requestResource.Path[len(a.mapping.Path):], func(path storage.FlowgentResourcePath) (guardmodel.SqlScope, error) {
			mapping := a.mapping
			mapping.Path = append(append([]guardmodel.PathMap(nil), a.mapping.Path...), path...)
			return guardaccess.ScopeForAction(requestAccess, requestAccess.Action, mapping)
		})
		next.ServeHTTP(w, r.WithContext(resolved))
	})
}

// InternalMiddleware marks the trusted Flowgent control-plane listener with a
// dummy SDK scope. It performs no authentication and must never be exposed by
// an Internet-facing Service or Gateway.
func (a *Adapter) InternalMiddleware(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		ctx := storage.WithFlowgentSqlScope(r.Context(), storage.DummyFlowgentSqlScope())
		next.ServeHTTP(w, r.WithContext(ctx))
	})
}

func actionForMethod(method string) (string, bool) {
	switch method {
	case http.MethodGet, http.MethodHead:
		return ActionRead, true
	case http.MethodPost, http.MethodPut, http.MethodPatch:
		return ActionOperate, true
	case http.MethodDelete:
		return ActionDelete, true
	default:
		return "", false
	}
}

// PrincipalID returns the principal verified by the AuthGuard SDK. Internal
// control-plane requests intentionally use a stable system actor.
func PrincipalID(r *http.Request) string {
	return PrincipalIDFromContext(r.Context())
}

func PrincipalIDFromContext(ctx context.Context) string {
	requestAccess, ok := guardaccess.RequestAccess(ctx)
	if !ok || strings.TrimSpace(requestAccess.PrincipalID) == "" {
		return internalActor
	}
	return requestAccess.PrincipalID
}

// CheckA2AAccess requires the dedicated namespace-administration resource.
func CheckA2AAccess(ctx context.Context) error {
	request, ok := guardaccess.RequestAccess(ctx)
	if !ok {
		return fmt.Errorf("A2A requires AuthGuard access context")
	}
	resource, err := guardutil.ParseURNPattern(request.ResourceURN)
	if err != nil || resource.ResourceType != "a2a" {
		return fmt.Errorf("A2A requires its namespace administration policy")
	}
	return nil
}

// CheckA2ANamespace binds a protected RPC payload to the namespace authorized by the Gateway.
func CheckA2ANamespace(ctx context.Context, namespace string) error {
	request, ok := guardaccess.RequestAccess(ctx)
	if !ok {
		return nil
	}
	resource, err := guardutil.ParseURNPattern(request.ResourceURN)
	if err != nil || len(resource.Path) != 4 || resource.Path[2] != namespace {
		return fmt.Errorf("A2A request is outside the authorized namespace")
	}
	return nil
}

func matchesConstraint(constraints map[string]string, key, value string) bool {
	constraint, exists := constraints[key]
	return !exists || value != "" && constraint == value
}

func defaultValue(value, fallback string) string {
	if value = strings.TrimSpace(value); value != "" {
		return value
	}
	return fallback
}
