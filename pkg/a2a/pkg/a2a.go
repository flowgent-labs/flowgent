// Package a2a provides the A2A protocol administration server.
// It exposes AgentGraph CRUD and GraphRun lifecycle control to external
// Admin Agent systems via the A2A JSON-RPC protocol.
package a2a

import (
	"context"
	"encoding/json"
	"fmt"
	"log"
	"log/slog"
	"net/http"
	"os"
	"os/signal"
	"strings"
	"syscall"
	"time"

	"github.com/a2aproject/a2a-go/a2a"
	"github.com/a2aproject/a2a-go/a2asrv"
	"github.com/a2aproject/a2a-go/a2asrv/eventqueue"

	"github.com/flowgent-labs/flowgent/api/pkg/authz"
	"github.com/flowgent-labs/flowgent/common/pkg/utils"
	"github.com/flowgent-labs/flowgent/config/pkg/config"
	"github.com/flowgent-labs/flowgent/core/pkg/client"
	"github.com/flowgent-labs/flowgent/model/pkg/entities"
	storage "github.com/flowgent-labs/flowgent/storage/pkg"
)

// FlowgentA2AServer is the standalone A2A protocol administration server.
type FlowgentA2AServer struct {
	cfg        *config.FlowgentConfig
	httpServer *http.Server
	store      storage.IStorage
}

// NewFlowgentA2AServer creates the A2A server with all handlers registered.
// It does not start listening.
func NewFlowgentA2AServer(cfg *config.FlowgentConfig) (*FlowgentA2AServer, error) {
	backingStore := storage.InitStorage(cfg)
	taskStore, err := NewPersistentTaskStore(backingStore)
	if err != nil {
		_ = backingStore.Close()
		return nil, err
	}
	httpServer, err := NewHTTPServer(cfg, taskStore)
	if err != nil {
		_ = backingStore.Close()
		return nil, err
	}
	return &FlowgentA2AServer{
		cfg:        cfg,
		httpServer: httpServer,
		store:      backingStore,
	}, nil
}

// NewHTTPServer creates the canonical A2A HTTP server used by both standalone
// and all-in-one modes. Callers own the supplied noderun store and server lifecycle.
func NewHTTPServer(cfg *config.FlowgentConfig, taskStore a2asrv.TaskStore) (*http.Server, error) {
	executor := &adminAgentHandler{apiServerURL: cfg.Runtime.APIServerURL}

	handler := a2asrv.NewHandler(executor, a2asrv.WithTaskStore(taskStore))

	rpcPath := "/"
	if cfg.AuthGuardAdapter.Enabled {
		rpcPath = fmt.Sprintf("/api/v1/%s/a2a", cfg.Runtime.Namespace.DefaultNamespace)
	}

	card := &a2a.AgentCard{
		Name:               cfg.ServiceName + "-admin",
		Description:        "Flowgent Admin Agent — AgentGraph CRUD and GraphRun lifecycle control",
		URL:                fmt.Sprintf("http://%s:%d%s", cfg.A2A.Host, cfg.A2A.Port, strings.TrimSuffix(rpcPath, "/")),
		Version:            "dev",
		ProtocolVersion:    string(a2a.Version),
		PreferredTransport: a2a.TransportProtocolJSONRPC,
		Capabilities:       a2a.AgentCapabilities{Streaming: false},
		DefaultInputModes:  []string{"application/json", "text/plain"},
		DefaultOutputModes: []string{"application/json"},
		Skills: []a2a.AgentSkill{
			{ID: "list_agent_graphs", Name: "List AgentGraphs", Description: "List all agentgraph definitions"},
			{ID: "get_agent_graph", Name: "Get AgentGraph", Description: "Get a single agentgraph by ID"},
			{ID: "create_agent_graph", Name: "Create AgentGraph", Description: "Create a new agentgraph definition"},
			{ID: "update_agent_graph", Name: "Update AgentGraph", Description: "Update an existing agentgraph"},
			{ID: "delete_agent_graph", Name: "Delete AgentGraph", Description: "Delete an agentgraph definition"},
			{ID: "start_graph_run", Name: "Start GraphRun", Description: "Trigger a new graph run"},
			{ID: "cancel_graph_run", Name: "Cancel GraphRun", Description: "Cancel a running graph"},
			{ID: "get_graph_run", Name: "Get GraphRun", Description: "Query run status by ID"},
			{ID: "list_graph_runs", Name: "List GraphRuns", Description: "List recent runs"},
		},
	}

	mux := http.NewServeMux()
	mux.HandleFunc("GET /.well-known/agent.json", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(card)
	})
	mux.HandleFunc("GET /_/healthz", func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"status":"ok"}`))
	})
	adapter, err := authz.NewAdapter(cfg.AuthGuardAdapter)
	if err != nil {
		return nil, fmt.Errorf("AuthGuard adapter: %w", err)
	}
	jsonRPC := a2asrv.NewJSONRPCHandler(handler)
	var rpc http.Handler = jsonRPC
	if cfg.AuthGuardAdapter.Enabled {
		rpc = http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if err := authz.CheckA2AAccess(r.Context()); err != nil {
				http.Error(w, http.StatusText(http.StatusForbidden), http.StatusForbidden)
				return
			}
			jsonRPC.ServeHTTP(w, r)
		})
	}
	mux.Handle(rpcPath, adapter.Middleware(rpc))

	readTO, _ := time.ParseDuration(cfg.Server.ReadTimeout)
	if readTO == 0 {
		readTO = 30 * time.Second
	}
	writeTO, _ := time.ParseDuration(cfg.Server.WriteTimeout)
	if writeTO == 0 {
		writeTO = 60 * time.Second
	}

	a2aAddr := fmt.Sprintf("%s:%d", cfg.A2A.Host, cfg.A2A.Port)
	return &http.Server{
		Addr: a2aAddr, Handler: mux,
		ReadTimeout: readTO, WriteTimeout: writeTO,
	}, nil
}

// Start begins listening and blocks until a shutdown signal is received.
func (s *FlowgentA2AServer) Start(ctx context.Context) error {
	go func() {
		slog.Info("A2A admin agent server starting", "addr", s.httpServer.Addr)
		if err := s.httpServer.ListenAndServe(); err != nil && err != http.ErrServerClosed {
			log.Fatalf("A2A server: %v", err)
		}
	}()

	sigCh := make(chan os.Signal, 1)
	signal.Notify(sigCh, syscall.SIGINT, syscall.SIGTERM)

	select {
	case <-ctx.Done():
		slog.Info("A2A server context cancelled, shutting down...")
	case <-sigCh:
		slog.Info("A2A server shutting down...")
	}

	return s.Shutdown()
}

// Shutdown gracefully stops the HTTP server.
func (s *FlowgentA2AServer) Shutdown() error {
	shutdownTO := 15 * time.Second
	if s.cfg != nil {
		if d, err := time.ParseDuration(s.cfg.Server.ShutdownTimeout); err == nil && d > 0 {
			shutdownTO = d
		}
	}
	shutdownCtx, cancel := context.WithTimeout(context.Background(), shutdownTO)
	defer cancel()
	err := s.httpServer.Shutdown(shutdownCtx)
	if s.store != nil {
		if closeErr := s.store.Close(); err == nil {
			err = closeErr
		}
	}
	return err
}

// ─── AdminAgentHandler (implements a2asrv.AgentExecutor) ──────

// adminAgentHandler dispatches A2A admin requests to the apiserver REST API.
type adminAgentHandler struct {
	apiServerURL string
}

// adminRequest is the expected JSON payload from admin agents.
type adminRequest struct {
	Action         string               `json:"action"`
	AgentGraphName string               `json:"agent_graph_name,omitempty"`
	GraphRunID     string               `json:"graph_run_id,omitempty"`
	Spec           *entities.AgentGraph `json:"spec,omitempty"`
	Vars           map[string]any       `json:"vars,omitempty"`
	Namespace      string               `json:"namespace,omitempty"`
}

func (h *adminAgentHandler) Execute(ctx context.Context, reqCtx *a2asrv.RequestContext, queue eventqueue.Queue) error {
	req := parseAdminRequest(reqCtx.Message)
	if req.Namespace == "" {
		req.Namespace = "default"
	}

	if err := authz.CheckA2ANamespace(ctx, req.Namespace); err != nil {
		return err
	}

	if reqCtx.StoredTask == nil {
		_ = queue.Write(ctx, a2a.NewStatusUpdateEvent(reqCtx, a2a.TaskStateSubmitted, nil))
	}
	_ = queue.Write(ctx, a2a.NewStatusUpdateEvent(reqCtx, a2a.TaskStateWorking, nil))

	result, err := h.dispatch(ctx, req)
	if err != nil {
		slog.Error("a2a admin action failed", "action", req.Action, "error", err)
		msg := a2a.NewMessage(a2a.MessageRoleAgent, &a2a.TextPart{Text: err.Error()})
		evt := a2a.NewStatusUpdateEvent(reqCtx, a2a.TaskStateFailed, msg)
		evt.Final = true
		return queue.Write(ctx, evt)
	}

	_ = queue.Write(ctx, a2a.NewArtifactEvent(reqCtx, &a2a.TextPart{Text: result}))

	evt := a2a.NewStatusUpdateEvent(reqCtx, a2a.TaskStateCompleted, nil)
	evt.Final = true
	return queue.Write(ctx, evt)
}

func (h *adminAgentHandler) Cancel(ctx context.Context, reqCtx *a2asrv.RequestContext, queue eventqueue.Queue) error {
	event := a2a.NewStatusUpdateEvent(reqCtx, a2a.TaskStateCanceled, nil)
	event.Final = true
	return queue.Write(ctx, event)
}

func (h *adminAgentHandler) dispatch(ctx context.Context, req *adminRequest) (string, error) {
	apiClient := client.NewFlowgentClient(h.apiServerURL)
	switch req.Action {
	case "list_agent_graphs":
		graphs, err := apiClient.ListAgentGraphs(ctx, req.Namespace)
		if err != nil {
			return "", err
		}
		b, _ := json.Marshal(graphs)
		return string(b), nil

	case "get_agent_graph":
		spec, err := apiClient.GetAgentGraph(ctx, req.Namespace, req.AgentGraphName)
		if err != nil {
			return "", err
		}
		if spec == nil {
			return `{"error":"not found"}`, nil
		}
		b, _ := json.Marshal(spec)
		return string(b), nil

	case "create_agent_graph":
		if req.Spec == nil {
			return "", fmt.Errorf("spec is required for create_agent_graph")
		}
		if err := apiClient.CreateAgentGraph(ctx, req.Namespace, req.Spec); err != nil {
			return "", err
		}
		return fmt.Sprintf(`{"status":"created","agent_graph_name":"%s"}`, req.Spec.Name), nil

	case "update_agent_graph":
		if req.Spec == nil {
			return "", fmt.Errorf("spec is required for update_agent_graph")
		}
		if err := apiClient.UpdateAgentGraph(ctx, req.Namespace, req.AgentGraphName, req.Spec); err != nil {
			return "", err
		}
		return fmt.Sprintf(`{"status":"updated","agent_graph_name":"%s"}`, req.AgentGraphName), nil

	case "delete_agent_graph":
		if err := apiClient.DeleteAgentGraph(ctx, req.Namespace, req.AgentGraphName); err != nil {
			return "", err
		}
		return fmt.Sprintf(`{"status":"deleted","agent_graph_name":"%s"}`, req.AgentGraphName), nil

	case "start_graph_run":
		trigger := entities.TriggerInfo{Type: "a2a", Source: "admin"}
		run, err := apiClient.TriggerRun(ctx, req.Namespace, req.AgentGraphName, req.Vars, trigger)
		if err != nil {
			return "", err
		}
		return fmt.Sprintf(`{"status":"triggered","agent_graph_name":"%s","graph_run_id":"%s"}`, req.AgentGraphName, run.GraphRunID), nil

	case "cancel_graph_run":
		if err := apiClient.CancelGraphRun(ctx, req.Namespace, req.GraphRunID); err != nil {
			return "", err
		}
		return fmt.Sprintf(`{"status":"cancelled","graph_run_id":"%s"}`, req.GraphRunID), nil

	case "get_graph_run":
		run, err := apiClient.GetGraphRun(ctx, req.Namespace, req.GraphRunID)
		if err != nil {
			return "", err
		}
		if run == nil {
			return `{"error":"not found"}`, nil
		}
		b, _ := json.Marshal(run)
		return string(b), nil

	case "list_graph_runs":
		runs, err := apiClient.ListGraphRuns(ctx, req.Namespace, "", "", "", req.AgentGraphName, 1, 50)
		if err != nil {
			return "", err
		}
		b, _ := json.Marshal(runs)
		return string(b), nil

	default:
		return "", fmt.Errorf("unknown admin action: %q (available: list_agent_graphs, get_agent_graph, create_agent_graph, update_agent_graph, delete_agent_graph, start_graph_run, cancel_graph_run, get_graph_run, list_graph_runs)", req.Action)
	}
}

// ─── Request Parsing ──────────────────────────────────────────

func parseAdminRequest(msg *a2a.Message) *adminRequest {
	req := &adminRequest{}
	if msg == nil {
		return req
	}
	for _, part := range msg.Parts {
		switch p := part.(type) {
		case *a2a.DataPart:
			applyAdminData(req, p.Data)
		case a2a.DataPart:
			applyAdminData(req, p.Data)
		case *a2a.TextPart:
			if p.Text != "" {
				req.Action = p.Text
			}
		case a2a.TextPart:
			if p.Text != "" {
				req.Action = p.Text
			}
		}
	}
	return req
}

func applyAdminData(req *adminRequest, data map[string]any) {
	if v, ok := data["action"].(string); ok {
		req.Action = v
	}
	if v, ok := data["agent_graph_name"].(string); ok {
		req.AgentGraphName = v
	}
	if v, ok := data["graph_run_id"].(string); ok {
		req.GraphRunID = v
	}
	if v, ok := data["vars"].(map[string]any); ok {
		req.Vars = v
	}
	if v, ok := data["namespace"].(string); ok {
		req.Namespace = v
	}
	if raw, ok := data["spec"]; ok {
		b, _ := json.Marshal(raw)
		var spec entities.AgentGraph
		if json.Unmarshal(b, &spec) == nil {
			req.Spec = &spec
		}
	}
}

// Ensure utils import is used (needed by callers for signal handling).
var _ = utils.StopByPID
