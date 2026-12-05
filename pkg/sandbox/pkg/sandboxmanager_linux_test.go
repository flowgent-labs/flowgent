//go:build linux

package sandbox

import (
	"context"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"testing"
	"time"

	model "github.com/flowgent-labs/flowgent/model/pkg"
	"github.com/flowgent-labs/flowgent/sandbox/pkg/seccomp"
)

func TestMain(m *testing.M) {
	if len(os.Args) > 1 && os.Args[1] == "sandbox-child" {
		if err := seccomp.ChildMain(); err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		os.Exit(0)
	}
	os.Exit(m.Run())
}

func TestInProcessSandboxAllowsDeclaredConnection(t *testing.T) {
	listener, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer listener.Close()
	go func() {
		connection, err := listener.Accept()
		if err == nil {
			defer connection.Close()
			_, _ = io.Copy(io.Discard, connection)
		}
	}()
	host, port, _ := net.SplitHostPort(listener.Addr().String())
	script := fmt.Sprintf("set -e\necho ok >/dev/tcp/%s/%s\nprintf '{\"ok\":true}\\n'\n", host, port)
	ctx, cancel := context.WithTimeout(context.Background(), 8*time.Second)
	defer cancel()
	workspace := t.TempDir()
	manager := &FlowgentSandboxManager{}
	result := manager.executeInProcess(ctx, workspace, script, "bash", &model.NetworkPolicy{
		Mode: "allowlist", Allowed: []string{listener.Addr().String()},
	}, workspace, nil, 8*time.Second)
	if result.Error != "" {
		t.Fatalf("sandbox connection failed: %s output=%v", result.Error, result.Output)
	}
}

func TestInProcessSandboxAllowsGitHTTPChild(t *testing.T) {
	directory := t.TempDir()
	for _, args := range [][]string{
		{"init", "-q", directory},
		{"-C", directory, "-c", "user.name=Flowgent Jaw", "-c", "user.email=jameswong1376@gmail.com", "commit", "--allow-empty", "-qm", "test: sandbox HTTP fixture"},
		{"-C", directory, "update-server-info"},
	} {
		if output, err := exec.Command("git", args...).CombinedOutput(); err != nil {
			t.Fatalf("git fixture: %v %s", err, output)
		}
	}
	server := httptest.NewServer(http.FileServer(http.Dir(directory + "/.git")))
	defer server.Close()
	endpoint := server.Listener.Addr().String()
	workspace := t.TempDir()
	ctx, cancel := context.WithTimeout(context.Background(), 8*time.Second)
	defer cancel()
	result := (&FlowgentSandboxManager{}).executeInProcess(ctx, workspace,
		"set -e\ngit -c http.proxy= -c http.version=HTTP/1.1 ls-remote "+server.URL+"\nprintf '{\"ok\":true}\n'\n", "bash",
		&model.NetworkPolicy{Mode: "allowlist", Allowed: []string{endpoint}}, workspace, nil, 8*time.Second)
	if result.Error != "" {
		t.Fatalf("git child failed: %s output=%v", result.Error, result.Output)
	}
}

func TestInProcessCancellationStopsDescendants(t *testing.T) {
	ctx, cancel := context.WithTimeout(context.Background(), 100*time.Millisecond)
	defer cancel()
	workspace := t.TempDir()
	started := time.Now()
	result := (&FlowgentSandboxManager{}).executeInProcess(ctx, workspace,
		"sleep 30 & wait\n", "bash", nil, workspace, nil, 8*time.Second)
	if result.Error == "" {
		t.Fatal("cancelled sandbox unexpectedly succeeded")
	}
	if elapsed := time.Since(started); elapsed > 3*time.Second {
		t.Fatalf("descendant retained the cancelled process pipes for %s", elapsed)
	}
}
