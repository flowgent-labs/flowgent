package api

import (
	"context"
	"fmt"
	"log"
	"log/slog"
	"net/http"
	"net/http/pprof"
	"os"
	"os/signal"
	"syscall"
	"time"

	mqtt "github.com/eclipse/paho.mqtt.golang"

	"github.com/flowgent-labs/flowgent/api/pkg/authz"
	handler "github.com/flowgent-labs/flowgent/api/pkg/handler"
	"github.com/flowgent-labs/flowgent/api/pkg/nodepayload"
	tracequery "github.com/flowgent-labs/flowgent/api/pkg/trace"
	tracing "github.com/flowgent-labs/flowgent/common/pkg/tracing"
	"github.com/flowgent-labs/flowgent/common/pkg/utils"
	"github.com/flowgent-labs/flowgent/config/pkg/config"
	"github.com/flowgent-labs/flowgent/model/pkg/entities"
	storage "github.com/flowgent-labs/flowgent/storage/pkg"
	graph "github.com/flowgent-labs/flowgent/storage/pkg/agentgraph"
	graphreleasestore "github.com/flowgent-labs/flowgent/storage/pkg/graphrelease"
)

// FlowgentApiServer is the sole DB client and REST API server. It serves
// CRUD endpoints for agents, graphs, runs, tasks, and notifications.
type FlowgentApiServer struct {
	cfg             *config.FlowgentConfig
	store           storage.IStorage
	outboxPublisher handler.MQTTPublisher

	restServer     *http.Server
	internalServer *http.Server
	ppServer       *http.Server
	otelProvider   *tracing.Provider
	nodePayloads   nodepayload.INodePayloadProvider

	// Handlers (set during construction)
	agentGraphHandler *handler.AgentGraphHandler
}

// NewFlowgentApiServer initializes the store, loads graphs from DB, creates
// all handlers, and registers REST routes. It does not start listening.
func NewFlowgentApiServer(cfg *config.FlowgentConfig) (*FlowgentApiServer, error) {
	if (cfg.Server.TLSCertFile == "") != (cfg.Server.TLSKeyFile == "") {
		return nil, fmt.Errorf("server.tls_cert_file and server.tls_key_file must be configured together")
	}
	slog.Info("Flowgent API Server — sole DB client, RESTful CRUD only")
	config.LogConfig(cfg)

	// ── Database ──
	storeImpl := storage.InitStorage(cfg)

	// ── Load agentgraphs from DB ──
	var agentGraphs []entities.AgentGraph
	subAgentGraphs := make(map[string]entities.AgentGraph)
	if dbAgentGraphs, dbSubGraphs, dberr := graph.LoadFromDB(context.Background(), storeImpl, cfg.Runtime.Namespace.DefaultNamespace); dberr != nil {
		slog.Warn("Failed to load agentgraphs from DB", "error", dberr)
	} else {
		agentGraphs = append(agentGraphs, dbAgentGraphs...)
		for k, v := range dbSubGraphs {
			subAgentGraphs[k] = v
		}
	}

	logger := utils.NewLogger(cfg.Logging.Mode, cfg.Logging.Level)
	payloadProvider, err := nodepayload.NewProvider(context.Background(), cfg.Storage.Artifacts)
	if err != nil {
		_ = storeImpl.Close()
		return nil, fmt.Errorf("create noderun payload provider: %w", err)
	}
	slog.Info("Task payload storage configured", "provider", payloadProvider.Name())

	// ── OTEL Tracing ──
	var otelProvider *tracing.Provider
	if cfg.Mgmt.OTEL.Enabled && cfg.Mgmt.OTEL.Endpoint != "" {
		otelCfg := &tracing.OTELConfig{
			Enabled:    cfg.Mgmt.OTEL.Enabled,
			Endpoint:   cfg.Mgmt.OTEL.Endpoint,
			Protocol:   cfg.Mgmt.OTEL.Protocol,
			Timeout:    cfg.Mgmt.OTEL.Timeout,
			SampleRate: cfg.Mgmt.OTEL.SampleRate,
		}
		provider, err := tracing.NewProvider(context.Background(), "flowgent-apiserver", "1.0", otelCfg, nil)
		if err != nil {
			slog.Warn("OTEL tracer provider init failed, tracing disabled", "error", err)
		} else {
			otelProvider = provider
			slog.Info("OTEL tracing enabled", "endpoint", cfg.Mgmt.OTEL.Endpoint)
		}
	}
	cleanupConstruction := func() {
		if otelProvider != nil {
			shutdownCtx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
			_ = otelProvider.Shutdown(shutdownCtx)
			cancel()
		}
		_ = payloadProvider.Close()
		_ = storeImpl.Close()
	}

	// ── MQTT Publisher (optional) ──
	var mqttPub handler.MQTTPublisher
	if cfg.Messager.Type == "mqtt" && cfg.Messager.MQTT.Broker != "" {
		mqttPub = newMQTTPublisher(cfg.Messager.MQTT.Broker,
			uniqueRawMQTTClientID(cfg.Messager.MQTT.ClientID),
			cfg.Messager.MQTT.Username,
			cfg.Messager.MQTT.Password)
	}

	// ── Handlers ──
	healthHandler := &handler.HealthHandler{}
	agentGraphHandler := handler.NewAgentGraphHandler(storeImpl, logger, agentGraphs, subAgentGraphs, cfg.Runtime.Namespace.NamespacePrefix, cfg.Runtime.Namespace.DefaultNamespace, runtimeSessionNamespace(cfg), mqttPub)
	agentHandler := handler.NewAgentDefHandler(storeImpl, logger)
	skillHandler := handler.NewSkillHandler(storeImpl)
	humanHandler := handler.NewHumanHandler(storeImpl, mqttPub, logger)
	runHandler := handler.NewGraphRunHandler(storeImpl, payloadProvider, mqttPub, logger)
	notifHandler, err := handler.NewNotifierHandler(storeImpl, cfg.Notifier, mqttPub, logger)
	if err != nil {
		cleanupConstruction()
		return nil, fmt.Errorf("notification secret encryption: %w", err)
	}
	llmProviderHandler := handler.NewLlmProviderHandler(storeImpl)
	mcpHandler := handler.NewMcpHandler(storeImpl)
	webhookHandler := handler.NewWebhookHandler(agentGraphHandler, logger, cfg.Runtime.Namespace.DefaultNamespace)
	knowledgeHandler := handler.NewKnowledgeHandler(storeImpl)
	jaegerClient, err := tracequery.NewJaegerClientFromConfig(cfg.Mgmt.OTEL)
	if err != nil {
		cleanupConstruction()
		return nil, fmt.Errorf("create Jaeger query client: %w", err)
	}
	traceHandler := handler.NewTraceHandler(storeImpl, jaegerClient)
	graphReleaseRepository, err := graphreleasestore.NewRepository(storeImpl)
	if err != nil {
		cleanupConstruction()
		return nil, fmt.Errorf("graph release repository: %w", err)
	}
	graphReleaseHandler := handler.NewAgentGraphReleaseHandler(graphReleaseRepository, agentGraphHandler)
	runtimeConfigHandler, err := handler.NewRuntimeConfigHandler(storeImpl, cfg.Notifier.SecretEncryption)
	if err != nil {
		cleanupConstruction()
		return nil, fmt.Errorf("runtime configuration secrets: %w", err)
	}
	slog.Info("AgentGraphs registered", "count", len(agentGraphs)+len(subAgentGraphs))

	// ── Routes ──
	restMux := RegisterRESTRoutes(healthHandler, agentGraphHandler, agentHandler, skillHandler,
		runHandler, humanHandler, notifHandler, nil, llmProviderHandler, mcpHandler, webhookHandler, knowledgeHandler, traceHandler, graphReleaseHandler, runtimeConfigHandler)
	adapter, err := authz.NewAdapter(cfg.AuthGuardAdapter)
	if err != nil {
		cleanupConstruction()
		return nil, fmt.Errorf("AuthGuard adapter: %w", err)
	}
	var restHandler http.Handler = adapter.Middleware(restMux)

	readTO, _ := time.ParseDuration(cfg.Server.ReadTimeout)
	if readTO == 0 {
		readTO = 30 * time.Second
	}
	writeTO, _ := time.ParseDuration(cfg.Server.WriteTimeout)
	if writeTO == 0 {
		writeTO = 60 * time.Second
	}

	restAddr := fmt.Sprintf("%s:%d", cfg.Server.Host, cfg.Server.Port)
	restSrv := &http.Server{
		Addr:           restAddr,
		Handler:        restHandler,
		ReadTimeout:    readTO,
		WriteTimeout:   writeTO,
		MaxHeaderBytes: cfg.Server.MaxBodyBytes,
	}
	var internalSrv *http.Server
	if cfg.Server.InternalPort > 0 {
		if cfg.Server.InternalPort == cfg.Server.Port {
			cleanupConstruction()
			return nil, fmt.Errorf("server.internal_port must differ from server.port")
		}
		internalSrv = &http.Server{
			Addr:           fmt.Sprintf("%s:%d", cfg.Server.Host, cfg.Server.InternalPort),
			Handler:        adapter.InternalMiddleware(restMux),
			ReadTimeout:    readTO,
			WriteTimeout:   writeTO,
			MaxHeaderBytes: cfg.Server.MaxBodyBytes,
		}
	}

	srv := &FlowgentApiServer{
		cfg:               cfg,
		store:             storeImpl,
		outboxPublisher:   mqttPub,
		restServer:        restSrv,
		internalServer:    internalSrv,
		otelProvider:      otelProvider,
		nodePayloads:      payloadProvider,
		agentGraphHandler: agentGraphHandler,
	}

	// ── Pprof ──
	if cfg.Mgmt.Enabled && cfg.Mgmt.PProf.Enabled {
		ppMux := http.NewServeMux()
		ppMux.HandleFunc("GET /debug/pprof/", pprof.Index)
		ppMux.HandleFunc("GET /debug/pprof/cmdline", pprof.Cmdline)
		ppMux.HandleFunc("GET /debug/pprof/profile", pprof.Profile)
		ppMux.HandleFunc("GET /debug/pprof/symbol", pprof.Symbol)
		ppMux.HandleFunc("GET /debug/pprof/trace", pprof.Trace)
		bind := cfg.Mgmt.PProf.ServerBind
		if bind == "" {
			bind = fmt.Sprintf("%s:%d", cfg.Mgmt.Host, cfg.Mgmt.Port)
		}
		srv.ppServer = &http.Server{Addr: bind, Handler: ppMux}
	}

	return srv, nil
}

// Start begins listening on the REST and pprof ports, then blocks until a
// shutdown signal is received. It handles graceful shutdown internally.
func (s *FlowgentApiServer) Start(ctx context.Context) error {
	if s.outboxPublisher != nil {
		go storage.RunOutboxPublisher(ctx, s.store.DB(), s.outboxPublisher.Publish)
	}
	go func() {
		slog.Info("REST API server", "addr", s.restServer.Addr)
		if err := ListenAndServeREST(s.restServer, s.cfg.Server); err != nil && err != http.ErrServerClosed {
			log.Fatalf("REST server: %v", err)
		}
	}()
	if s.internalServer != nil {
		go func() {
			slog.Info("Internal control-plane API server", "addr", s.internalServer.Addr)
			if err := s.internalServer.ListenAndServe(); err != nil && err != http.ErrServerClosed {
				log.Fatalf("internal control-plane server: %v", err)
			}
		}()
	}

	if s.ppServer != nil {
		go func() {
			slog.Info("pprof", "addr", s.ppServer.Addr)
			if err := s.ppServer.ListenAndServe(); err != nil && err != http.ErrServerClosed {
				slog.Warn("pprof server", "error", err)
			}
		}()
	}

	sigCh := make(chan os.Signal, 1)
	signal.Notify(sigCh, syscall.SIGINT, syscall.SIGTERM)

	select {
	case <-ctx.Done():
		slog.Info("context cancelled, shutting down...")
	case sig := <-sigCh:
		slog.Info("signal received, shutting down...", "signal", sig)
	}

	return s.Shutdown()
}

// Shutdown gracefully stops the REST and pprof servers.
func (s *FlowgentApiServer) Shutdown() error {
	shutdownTO := 15 * time.Second
	if s.cfg != nil {
		if d, err := time.ParseDuration(s.cfg.Server.ShutdownTimeout); err == nil && d > 0 {
			shutdownTO = d
		}
	}

	shutdownCtx, cancel := context.WithTimeout(context.Background(), shutdownTO)
	defer cancel()

	if s.restServer != nil {
		if err := s.restServer.Shutdown(shutdownCtx); err != nil {
			slog.Error("REST server shutdown", "error", err)
		}
	}
	if s.internalServer != nil {
		if err := s.internalServer.Shutdown(shutdownCtx); err != nil {
			slog.Error("internal control-plane server shutdown", "error", err)
		}
	}
	if s.ppServer != nil {
		s.ppServer.Close()
	}
	if s.store != nil {
		if closer, ok := s.store.(interface{ Close() error }); ok {
			closer.Close()
		}
	}
	if s.otelProvider != nil {
		if err := s.otelProvider.Shutdown(shutdownCtx); err != nil {
			slog.Warn("OTEL provider shutdown", "error", err)
		}
	}
	if s.nodePayloads != nil {
		if err := s.nodePayloads.Close(); err != nil {
			slog.Warn("noderun payload provider shutdown", "error", err)
		}
	}
	return nil
}

// newMQTTPublisher creates a direct MQTT publisher that sends raw payload
// bytes without wrapping in InterMessage.
func newMQTTPublisher(broker, clientID, username, password string) handler.MQTTPublisher {
	if broker == "" {
		return nil
	}
	opts := mqtt.NewClientOptions().
		AddBroker(broker).
		SetClientID(clientID).
		SetCleanSession(true).
		SetKeepAlive(30 * time.Second).
		SetPingTimeout(10 * time.Second).
		SetConnectTimeout(10 * time.Second).
		SetConnectRetry(true).
		SetAutoReconnect(true).
		SetMaxReconnectInterval(30 * time.Second)
	if username != "" {
		opts.SetUsername(username)
	}
	if password != "" {
		opts.SetPassword(password)
	}
	client := mqtt.NewClient(opts)
	if token := client.Connect(); !token.WaitTimeout(15 * time.Second) {
		slog.Warn("mqtt broker connect pending; durable outbox will retry")
		return &rawMQTTPublisher{client: client}
	} else if token.Error() != nil {
		slog.Warn("mqtt broker not available, lifecycle events disabled", "error", token.Error())
		return nil
	}
	slog.Info("MQTT lifecycle event publishing enabled", "broker", broker, "client_id", clientID)
	return &rawMQTTPublisher{client: client}
}

type rawMQTTPublisher struct {
	client mqtt.Client
}

func (p *rawMQTTPublisher) Publish(ctx context.Context, topic string, payload []byte) error {
	token := p.client.Publish(topic, 1, false, payload)
	if !token.WaitTimeout(5 * time.Second) {
		return fmt.Errorf("mqtt publish timeout")
	}
	if token.Error() != nil {
		return token.Error()
	}
	return nil
}

func uniqueRawMQTTClientID(base string) string {
	if base == "" {
		base = "flowgent-apiserver"
	}
	host, err := os.Hostname()
	if err != nil || host == "" {
		return base
	}
	return fmt.Sprintf("%s-%s", base, host)
}

func runtimeSessionNamespace(cfg *config.FlowgentConfig) string {
	if cfg != nil {
		if cfg.Runtime.K8sNamespace != "" {
			return cfg.Runtime.K8sNamespace
		}
		if cfg.Runtime.SystemNamespace != "" {
			return cfg.Runtime.SystemNamespace
		}
	}
	if podNS := os.Getenv("POD_NAMESPACE"); podNS != "" {
		return podNS
	}
	return "default"
}
