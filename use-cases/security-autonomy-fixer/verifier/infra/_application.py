#!/usr/bin/env python3
"""
Deploy Script S11 — Flowgent Helm deployment and readiness check.

Fully redeploys the Flowgent Helm chart and waits for all pods to be Ready
before handing off to the verifier suite.

Invoked only through ``runner.py`` via ``KubernetesDeployer``.
"""

from __future__ import annotations

import base64
import copy
import ipaddress
import json
import os
import re
import socket
import subprocess
import time
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import requests
import yaml
from util.constant import E2EOtherDefinitions as config
from util.images import E2EImagesDefinitions
from util.kubernetes import E2EKubernetesDeployer

from verifier.context import BaseDeployer

HELM_CHART = config.HELM_CHART
from util.process import E2EProcessHelper

from verifier.context import VerificationContext

DEFAULT_NAMESPACE = config.SYSTEM_NAMESPACE
DEFAULT_RELEASE = config.RELEASE_NAME
DEFAULT_TIMEOUT = 300
FLOWGENT_IMAGE = E2EImagesDefinitions.get("flowgent")
WORKLOAD_NAMESPACE_PREFIX = os.getenv(
    "FLOWGENT_K8S_WORKLOAD_NAMESPACE_PREFIX",
    f"{config.RESOURCE_PREFIX}-workload-",
)
TENANT_NAMESPACE = os.getenv("FLOWGENT_NAMESPACE_ID", config.NAMESPACE_ID)
RUNTIME_CREDENTIAL_SECRET = os.getenv(
    "FLOWGENT_E2E_RUNTIME_SECRET", "flowgent-runtime-env"
)
RUNTIME_CREDENTIAL_KEYS = (
    "GITHUB_TOKEN",
    "GH_TOKEN",
    "SONARQUBE_TOKEN",
    "SONARQUBE_MCP_URL",
    "SONAR_SCANNER_MCP_URL",
    "SONAR_SCANNER_API_TOKEN",
    "DEEPSEEK_API_KEY",
    "DEEPSEEK_API_KEY_FLOWGENT",
    "FLOWGENT_E2E_LLM_API_KEY",
)
RUNTIME_PROXY_KEYS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
)
PROXY_ALLOWLIST_ENV = "FLOWGENT_E2E_PROXY_ALLOWLIST_ENTRY"
NOTIFICATION_TOKEN_ENV = "FLOWGENT_E2E_NOTIFICATION_TOKEN"
NOTIFICATION_KEY_ENV = "FLOWGENT_NOTIFICATION_KEY_V1"
NOTIFICATION_KEY_NAME = "key-v1"
NOTIFICATION_RECEIVER = "mock-notification"
MOCK_NOTIFICATION_SCRIPT = (
    config.USE_CASE_DIR
    / "deploy"
    / "mock-notification-service"
    / "source"
    / "server.py"
)
NO_PROXY_DEFAULTS = (
    "localhost",
    "127.0.0.1",
    "::1",
    ".svc",
    ".svc.cluster.local",
    ".cluster.local",
    "10.0.0.0/8",
    "172.16.0.0/12",
    "192.168.0.0/16",
    f"{config.RELEASE_NAME}-apiserver",
    f"{config.RELEASE_NAME}-emqx",
    f"{config.RELEASE_NAME}-jaeger",
)
HOST_WORKSPACE = os.path.realpath(
    os.getenv("FLOWGENT_E2E_HOST_WORKSPACE", "/mnt/disk1/flowgent/e2e")
)


class FlowgentRuntime:
    """Class-owned operations for flowgent."""

    @staticmethod
    def _select_kubeconfig() -> str:
        return config.K8S_KUBECONFIG

    @staticmethod
    def _kubectl(args, timeout=60):
        return E2EProcessHelper.legacy(["kubectl"] + args, timeout=timeout)

    @staticmethod
    def _helm(args, timeout=300):
        return E2EProcessHelper.legacy(["helm"] + args, timeout=timeout)

    @staticmethod
    def _ensure_namespace(namespace: str, component: str) -> None:
        if not namespace.startswith(f"{config.RESOURCE_PREFIX}-"):
            raise ValueError(
                f"E2E namespace must start with {config.RESOURCE_PREFIX}-: {namespace}"
            )
        manifest = {
            "apiVersion": "v1",
            "kind": "Namespace",
            "metadata": {
                "name": namespace,
                "labels": {
                    "flowgent.io/e2e-owner": config.RESOURCE_PREFIX,
                    "flowgent.io/e2e-component": component,
                },
            },
        }
        result = subprocess.run(
            ["kubectl", "apply", "-f", "-"],
            input=json.dumps(manifest),
            capture_output=True,
            text=True,
            timeout=30,
        )
        if result.returncode != 0:
            raise RuntimeError(
                f"apply namespace {namespace} failed: {result.stderr[-400:]}"
            )

    @staticmethod
    def _run_sensitive(cmd, printable, timeout=120, input_text=None, print_stdout=True):
        """Run a command whose argv/stdin may contain credentials without logging them."""
        print(f"  $ {printable}")
        try:
            result = subprocess.run(
                cmd,
                input=input_text,
                timeout=timeout,
                capture_output=True,
                text=True,
            )
            if print_stdout and result.stdout:
                for line in result.stdout.splitlines():
                    print(f"    {line}")
            if result.stderr:
                for line in result.stderr.splitlines():
                    print(f"    [stderr] {line}")
            return result.returncode, result.stdout.strip()
        except subprocess.TimeoutExpired:
            print(f"    ERROR: timed out after {timeout}s")
            return 1, ""
        except FileNotFoundError:
            print(f"    ERROR: command not found: {cmd[0]}")
            return 1, ""

    @staticmethod
    def _cleanup_runtime_resources(system_namespace=DEFAULT_NAMESPACE):
        print("\n-- Cleaning runtime-cluster resources --")
        # Never use cluster-wide Flowgent labels here: the adjacent AuthGuard E2E
        # and older Flowgent releases may be running concurrently on this host.
        for ns in sorted({system_namespace, FlowgentRuntime._workload_namespace()}):
            FlowgentRuntime._kubectl(
                [
                    "delete",
                    "deployment",
                    "-n",
                    ns,
                    "-l",
                    "app.kubernetes.io/component in (taskmanager,sandbox)",
                    "--ignore-not-found=true",
                    "--force",
                    "--grace-period=0",
                ],
                timeout=120,
            )
            FlowgentRuntime._kubectl(
                [
                    "delete",
                    "pod",
                    "-n",
                    ns,
                    "-l",
                    "flowgent/role in (worker,sandbox-worker)",
                    "--ignore-not-found=true",
                    "--force",
                    "--grace-period=0",
                    "--wait=false",
                ],
                timeout=60,
            )
        workload_ns = FlowgentRuntime._workload_namespace()
        FlowgentRuntime._kubectl(
            [
                "delete",
                "deployment",
                "-n",
                workload_ns,
                "-l",
                "flowgent.io/runtime-boundary=graph-jobmanager",
                "--ignore-not-found=true",
                "--force",
                "--grace-period=0",
            ],
            timeout=120,
        )
        FlowgentRuntime._kubectl(
            [
                "delete",
                "pod",
                "-n",
                workload_ns,
                "-l",
                "flowgent.io/runtime-boundary=graph-jobmanager",
                "--ignore-not-found=true",
                "--force",
                "--grace-period=0",
                "--wait=false",
            ],
            timeout=60,
        )
        FlowgentRuntime._wait_labeled_resources_gone(
            "deployments",
            "flowgent.io/runtime-boundary=graph-jobmanager",
            workload_ns,
            timeout=60,
        )
        FlowgentRuntime._wait_labeled_resources_gone(
            "pods",
            "flowgent.io/runtime-boundary=graph-jobmanager",
            workload_ns,
            timeout=60,
        )
        FlowgentRuntime._cleanup_runtime_workspace()

    @staticmethod
    def _cleanup_runtime_workspace():
        """Remove only regenerable E2E runtime workspaces after all app pods exit."""
        tenant_workspace = os.path.realpath(
            os.path.join(HOST_WORKSPACE, TENANT_NAMESPACE)
        )
        if (
            not os.path.isdir(tenant_workspace)
            or tenant_workspace == HOST_WORKSPACE
            or os.path.commonpath((HOST_WORKSPACE, tenant_workspace)) != HOST_WORKSPACE
        ):
            return
        result = subprocess.run(
            ["sudo", "find", tenant_workspace, "-mindepth", "1", "-depth", "-delete"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            timeout=120,
        )
        if result.returncode != 0:
            print(
                f"  WARN: E2E workspace cleanup incomplete: {result.stderr.strip()[:300]}"
            )
            return
        print(f"  E2E runtime workspace cleaned: {tenant_workspace}")

    @staticmethod
    def _wait_labeled_resources_gone(kind, selector, namespace, timeout=60):
        deadline = time.time() + timeout
        while time.time() < deadline:
            rc, out = FlowgentRuntime._kubectl(
                ["get", kind, "-n", namespace, "-l", selector, "-o", "json"], timeout=20
            )
            if rc != 0:
                time.sleep(2)
                continue
            try:
                items = json.loads(out).get("items", [])
            except json.JSONDecodeError:
                time.sleep(2)
                continue
            if not items:
                print(f"  {kind} with {selector}: cleaned")
                return True
            names = [
                f"{i.get('metadata', {}).get('namespace')}/{i.get('metadata', {}).get('name')}"
                for i in items[:5]
            ]
            print(f"  Waiting for {len(items)} {kind} to disappear: {names}")
            time.sleep(3)
        print(f"  WARN: {kind} with {selector} still exist after {timeout}s")
        return False

    @staticmethod
    def cleanup_after_run(release, namespace):
        """Remove the full E2E topology and verify that no owned objects remain."""
        print("\n-- Cleaning isolated Flowgent E2E deployment --")
        from util.kubernetes import E2EKubernetesCleaner

        cleaner = E2EKubernetesCleaner(
            resource_prefix=config.RESOURCE_PREFIX,
            releases=(
                (release, namespace),
                (config.AUTHGUARD_RELEASE_NAME, config.AUTHGUARD_NAMESPACE),
                (f"{config.RESOURCE_PREFIX}-cert-manager", config.AUTHGUARD_NAMESPACE),
            ),
            namespaces=(*config.K8S_MANAGED_NAMESPACES, namespace),
        )
        return cleaner.run(
            before_namespace_delete=lambda: FlowgentRuntime._cleanup_runtime_resources(
                namespace
            )
        )

    @staticmethod
    def _runtime_env(namespace, release):
        from verifier.infra._postgres import PgvectorRuntime

        pg_host = PgvectorRuntime.service_fqdn()
        pg_port = "5432"
        pg_user = os.getenv("FLOWGENT_PG_USER", "test")
        pg_password = os.getenv("FLOWGENT_PG_PASSWORD", "test")
        pg_database = os.getenv("FLOWGENT_PG_DATABASE", "flowgent")
        pg_dsn = (
            f"postgres://{pg_user}:{pg_password}@{pg_host}:{pg_port}/{pg_database}"
            f"?sslmode=disable&options=-csearch_path%3D{config.PG_SCHEMA}"
        )
        mqtt_broker = f"tcp://{release}-emqx.{namespace}.svc.cluster.local:1883"
        api_url = f"http://{release}-apiserver.{namespace}.svc.cluster.local:9990"
        jaeger_endpoint = f"{release}-jaeger.{namespace}.svc.cluster.local:4318"
        return {
            "FLOWGENT__STORAGE__TYPE": "POSTGRE",
            "FLOWGENT__STORAGE__POSTGRES__DSN": pg_dsn,
            "FLOWGENT__STORAGE__POSTGRES__SCHEMA": config.PG_SCHEMA,
            "FLOWGENT__STORAGE__POSTGRES__HOST": pg_host,
            "FLOWGENT__STORAGE__POSTGRES__PORT": pg_port,
            "FLOWGENT__STORAGE__POSTGRES__USERNAME": pg_user,
            "FLOWGENT__STORAGE__POSTGRES__PASSWORD": pg_password,
            "FLOWGENT__STORAGE__POSTGRES__DATABASE": pg_database,
            "FLOWGENT__MESSAGER__TYPE": "mqtt",
            "FLOWGENT__MESSAGER__MQTT__BROKER": mqtt_broker,
            "FLOWGENT__RUNTIME__API_SERVER_URL": api_url,
            "FLOWGENT__RUNTIME__SYSTEM_NAMESPACE": namespace,
            "FLOWGENT__RUNTIME__K8S_NAMESPACE": namespace,
            "FLOWGENT__RUNTIME__NAMESPACE__DEFAULT_NAMESPACE": TENANT_NAMESPACE,
            "FLOWGENT__RUNTIME__NAMESPACE__NAMESPACE_PREFIX": WORKLOAD_NAMESPACE_PREFIX,
            "FLOWGENT__RUNTIME__RESOURCE_OWNER": "flowgent",
            "FLOWGENT__RUNTIME__JM_IMAGE": FLOWGENT_IMAGE,
            "FLOWGENT__RUNTIME__TM_IMAGE": FLOWGENT_IMAGE,
            "FLOWGENT__SANDBOX__DEPLOYMENT__IMAGE": FLOWGENT_IMAGE,
            "FLOWGENT__MGMT__OTEL__ENDPOINT": jaeger_endpoint,
        }

    @staticmethod
    def _set_runtime_env(namespace, release, deployments):
        env_map = FlowgentRuntime._runtime_env(namespace, release)
        env_args = [f"{k}={v}" for k, v in env_map.items()]
        ok = True
        for deploy in deployments:
            rc, _ = FlowgentRuntime._run_sensitive(
                [
                    "kubectl",
                    "set",
                    "env",
                    f"deployment/{deploy}",
                    "-n",
                    namespace,
                    *env_args,
                ],
                f"kubectl set env deployment/{deploy} -n {namespace} <runtime env redacted>",
                timeout=60,
            )
            if rc != 0:
                ok = False
                continue
            # E2E resets the database schema before every run. Helm/set-env may
            # otherwise leave an unchanged process connected to the newly empty
            # schema, so force the owning binary to rerun its migrations.
            restart_rc, _ = FlowgentRuntime._kubectl(
                [
                    "rollout",
                    "restart",
                    f"deployment/{deploy}",
                    "-n",
                    namespace,
                ],
                timeout=60,
            )
            ok = ok and restart_rc == 0
        return ok

    @staticmethod
    def export_notification_encryption_key(namespace: str, release: str) -> None:
        """Share the release-local encryption domain with the host CLI.

        The console importer writes the same encrypted channel records as the
        API server and notifier. Keep this key in memory and never print it.
        """
        secret_name = f"{release}-notification-encryption"
        result = subprocess.run(
            ["kubectl", "get", "secret", secret_name, "-n", namespace, "-o", "json"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if result.returncode != 0:
            raise RuntimeError(
                f"notification encryption Secret is unavailable: {namespace}/{secret_name}"
            )
        encoded = (
            json.loads(result.stdout).get("data", {}).get(NOTIFICATION_KEY_NAME, "")
        )
        try:
            key = base64.b64decode(encoded, validate=True).decode("ascii")
            raw_key = base64.b64decode(key, validate=True)
        except (ValueError, UnicodeDecodeError) as exc:
            raise RuntimeError(
                "notification encryption Secret contains an invalid key"
            ) from exc
        if len(raw_key) != 32:
            raise RuntimeError("notification encryption key must decode to 32 bytes")
        os.environ[NOTIFICATION_KEY_ENV] = key

    @staticmethod
    def _workload_namespace():
        return f"{WORKLOAD_NAMESPACE_PREFIX}{TENANT_NAMESPACE}"

    @staticmethod
    def _kubectl_jsonpath(jsonpath):
        result = subprocess.run(
            ["kubectl", "get", "nodes", "-o", f"jsonpath={jsonpath}"],
            capture_output=True,
            text=True,
            timeout=20,
        )
        if result.returncode != 0:
            return ""
        return result.stdout.strip()

    @staticmethod
    def _node_internal_ip():
        return FlowgentRuntime._kubectl_jsonpath(
            '{.items[0].status.addresses[?(@.type=="InternalIP")].address}'
        )

    @staticmethod
    def _pod_proxy_host():
        override = os.getenv("FLOWGENT_E2E_POD_PROXY_HOST")
        if override:
            return override
        # A host proxy that listens beyond loopback is reachable through the
        # node's InternalIP.  The first PodCIDR address is commonly a CNI bridge,
        # but k3s/firewall rules do not guarantee that pods may connect back to it.
        node_ip = FlowgentRuntime._node_internal_ip()
        if node_ip:
            return node_ip
        pod_cidr = FlowgentRuntime._kubectl_jsonpath("{.items[0].spec.podCIDR}")
        if pod_cidr:
            try:
                network = ipaddress.ip_network(pod_cidr, strict=False)
                return str(next(network.hosts()))
            except Exception:
                pass
        return ""

    @staticmethod
    def _rewrite_local_proxy_for_pod(value):
        if not value:
            return value
        parsed = urlsplit(value)
        host = (parsed.hostname or "").lower()
        if host not in ("localhost", "127.0.0.1", "::1"):
            return value
        pod_host = FlowgentRuntime._pod_proxy_host()
        if not pod_host:
            return value
        userinfo = ""
        if parsed.username:
            userinfo = parsed.username
            if parsed.password:
                userinfo += f":{parsed.password}"
            userinfo += "@"
        port = f":{parsed.port}" if parsed.port else ""
        return urlunsplit(
            (
                parsed.scheme,
                f"{userinfo}{pod_host}{port}",
                parsed.path,
                parsed.query,
                parsed.fragment,
            )
        )

    @staticmethod
    def _proxy_allowlist_entry(proxy_data):
        for key in (
            "HTTPS_PROXY",
            "https_proxy",
            "HTTP_PROXY",
            "http_proxy",
            "ALL_PROXY",
            "all_proxy",
        ):
            value = proxy_data.get(key)
            if not value:
                continue
            parsed = urlsplit(value)
            host = parsed.hostname
            if not host:
                continue
            port = parsed.port
            if not port:
                port = 443 if parsed.scheme == "https" else 80
            return f"{host}:{port}"
        return "github.com"

    @staticmethod
    def configure_runtime_proxy_env():
        """Resolve pod-reachable proxy settings and their sandbox allowlist entry."""
        proxy_data = FlowgentRuntime._runtime_proxy_data()
        os.environ[PROXY_ALLOWLIST_ENV] = FlowgentRuntime._proxy_allowlist_entry(
            proxy_data
        )
        return proxy_data

    @staticmethod
    def _merge_no_proxy(existing):
        merged = []
        seen = set()
        for item in (existing or "").split(","):
            value = item.strip()
            if value and value not in seen:
                merged.append(value)
                seen.add(value)
        for value in NO_PROXY_DEFAULTS:
            if value not in seen:
                merged.append(value)
                seen.add(value)
        return ",".join(merged)

    @staticmethod
    def _runtime_proxy_data():
        data = {}
        for key in RUNTIME_PROXY_KEYS:
            value = os.environ.get(key)
            if value:
                data[key] = FlowgentRuntime._rewrite_local_proxy_for_pod(value)

        # A conventional HTTP forward proxy (including the local GFW proxy used
        # by this suite) serves both HTTP and HTTPS CONNECT traffic.  CI often
        # exports only one of HTTP_PROXY/HTTPS_PROXY, while runtime pods need the
        # canonical pair because different SDKs consult different variables.
        http_proxy = data.get("HTTP_PROXY") or data.get("http_proxy")
        https_proxy = data.get("HTTPS_PROXY") or data.get("https_proxy")
        if not http_proxy and https_proxy:
            data["HTTP_PROXY"] = https_proxy
        if not https_proxy and http_proxy:
            data["HTTPS_PROXY"] = http_proxy

        for upper, lower in (
            ("HTTP_PROXY", "http_proxy"),
            ("HTTPS_PROXY", "https_proxy"),
            ("ALL_PROXY", "all_proxy"),
        ):
            if upper in data and lower not in data:
                data[lower] = data[upper]
            if lower in data and upper not in data:
                data[upper] = data[lower]

        if data:
            no_proxy = FlowgentRuntime._merge_no_proxy(
                os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or ""
            )
            data["NO_PROXY"] = no_proxy
            data["no_proxy"] = no_proxy
        return data

    @staticmethod
    def _runtime_credential_data():
        # This value authenticates only the in-cluster deterministic fixture;
        # it is intentionally not a production credential.
        os.environ.setdefault("FLOWGENT_E2E_LLM_API_KEY", "e2e-fixture-only")
        data = {
            key: os.environ[key]
            for key in RUNTIME_CREDENTIAL_KEYS
            if os.environ.get(key)
        }
        if "GITHUB_TOKEN" not in data and data.get("GH_TOKEN"):
            data["GITHUB_TOKEN"] = data["GH_TOKEN"]
        if "DEEPSEEK_API_KEY_FLOWGENT" not in data and data.get("DEEPSEEK_API_KEY"):
            data["DEEPSEEK_API_KEY_FLOWGENT"] = data["DEEPSEEK_API_KEY"]
        if "DEEPSEEK_API_KEY" not in data and data.get("DEEPSEEK_API_KEY_FLOWGENT"):
            data["DEEPSEEK_API_KEY"] = data["DEEPSEEK_API_KEY_FLOWGENT"]
        proxy_data = FlowgentRuntime.configure_runtime_proxy_env()
        data.update(proxy_data)
        return data

    @staticmethod
    def _ensure_runtime_credential_secret(namespaces):
        data = FlowgentRuntime._runtime_credential_data()
        if not data:
            print(
                f"  WARN: no runtime credential env vars found; deleting stale {RUNTIME_CREDENTIAL_SECRET} secrets"
            )
            for ns in namespaces:
                FlowgentRuntime._kubectl(
                    [
                        "delete",
                        "secret",
                        RUNTIME_CREDENTIAL_SECRET,
                        "-n",
                        ns,
                        "--ignore-not-found=true",
                    ],
                    timeout=20,
                )
            return False

        encoded = {k: base64.b64encode(v.encode()).decode() for k, v in data.items()}
        ok = True
        for ns in namespaces:
            secret = {
                "apiVersion": "v1",
                "kind": "Secret",
                "metadata": {"name": RUNTIME_CREDENTIAL_SECRET, "namespace": ns},
                "type": "Opaque",
                "data": encoded,
            }
            result = subprocess.run(
                ["kubectl", "apply", "-f", "-"],
                input=json.dumps(secret),
                capture_output=True,
                text=True,
                timeout=30,
            )
            if result.returncode != 0:
                print(
                    f"  ERROR: apply runtime credential secret failed for {ns}: {result.stderr[:200]}"
                )
                ok = False
                continue
        if ok:
            print(
                f"  Runtime credential Secret ready: {RUNTIME_CREDENTIAL_SECRET} namespaces={','.join(namespaces)} keys={','.join(sorted(data))}"
            )
            print(
                f"  Runtime proxy allowlist entry: {os.environ.get(PROXY_ALLOWLIST_ENV, 'github.com')}"
            )
        return ok

    @staticmethod
    def _ensure_notification_receiver(namespace):
        from verifier.infra._mock_notification import MockNotificationDeployment

        return MockNotificationDeployment.deploy(namespace)

    @staticmethod
    def _ensure_notification_channel(namespace, release, receiver_namespace):
        """Provision the encrypted channel used by the console-mode E2E."""
        token = os.environ.get(NOTIFICATION_TOKEN_ENV, "")
        if not token:
            print("  ERROR: notification receiver token is unavailable")
            return False
        receiver_url = f"http://{NOTIFICATION_RECEIVER}.{receiver_namespace}.svc.cluster.local:8080"
        os.environ["FLOWGENT_E2E_NOTIFICATION_URL"] = receiver_url
        with (
            E2EKubernetesDeployer.port_forward(
                namespace, f"service/{release}-apiserver", 9990
            ) as api_port,
            requests.Session() as session,
        ):
            endpoint = f"http://127.0.0.1:{api_port}/api/v1/{TENANT_NAMESPACE}/notifications/channels"
            headers = {"Content-Type": "application/json"}
            session.trust_env = False
            try:
                response = session.get(endpoint, headers=headers, timeout=10)
                response.raise_for_status()
                for channel in response.json().get("items", []):
                    if channel.get(
                        "name"
                    ) == "security-autonomy-alerts" and channel.get("id"):
                        session.delete(
                            f"{endpoint}/{channel['id']}",
                            headers=headers,
                            timeout=10,
                        ).raise_for_status()
                response = session.post(
                    endpoint,
                    headers=headers,
                    json={
                        "name": "security-autonomy-alerts",
                        "provider": "webhook",
                        "enabled": True,
                        "config": {
                            "url": receiver_url,
                            "headers": {"Authorization": f"Bearer {token}"},
                        },
                    },
                    timeout=10,
                )
                if response.status_code != 201:
                    print(
                        f"  ERROR: notification channel create returned HTTP {response.status_code}"
                    )
                    return False
            except requests.RequestException as exc:
                print(
                    f"  ERROR: notification channel provisioning failed: {type(exc).__name__}"
                )
                return False
        print("  Encrypted notification channel ready: security-autonomy-alerts")
        return True

    @staticmethod
    def _wait_tcp(host, port, label, timeout=120):
        print(
            f"\n-- Waiting for {label} TCP readiness ({host}:{port}, timeout={timeout}s) --"
        )
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                with socket.create_connection((host, int(port)), timeout=2):
                    print(f"  {label} TCP ready: {host}:{port}")
                    return True
            except OSError as exc:
                print(f"  {label} not accepting connections yet: {exc}")
                time.sleep(3)
        print(f"  ERROR: {label} did not accept TCP connections within {timeout}s")
        return False

    @staticmethod
    def _ensure_workload_configmap(namespace, release):
        workload_ns = FlowgentRuntime._workload_namespace()
        print(f"\n-- Ensuring workload namespace config ({workload_ns}) --")
        create_ns = subprocess.run(
            [
                "kubectl",
                "create",
                "namespace",
                workload_ns,
                "--dry-run=client",
                "-o",
                "json",
            ],
            capture_output=True,
            text=True,
            timeout=20,
        )
        if create_ns.returncode != 0:
            print(f"  ERROR: render namespace failed: {create_ns.stderr[:200]}")
            return False
        apply_ns = subprocess.run(
            ["kubectl", "apply", "-f", "-"],
            input=create_ns.stdout,
            capture_output=True,
            text=True,
            timeout=30,
        )
        if apply_ns.returncode != 0:
            print(f"  ERROR: apply namespace failed: {apply_ns.stderr[:200]}")
            return False
        FlowgentRuntime._kubectl(
            [
                "label",
                "namespace",
                workload_ns,
                "flowgent.io/runtime-boundary=namespace",
                f"flowgent.io/namespace={TENANT_NAMESPACE}",
                f"flowgent.io/e2e-owner={config.RESOURCE_PREFIX}",
                "--overwrite",
            ],
            timeout=20,
        )

        rc, cm_json = FlowgentRuntime._run_sensitive(
            [
                "kubectl",
                "get",
                "configmap",
                f"{release}-config",
                "-n",
                namespace,
                "-o",
                "json",
            ],
            f"kubectl get configmap {release}-config -n {namespace} -o json <output redacted>",
            timeout=20,
            print_stdout=False,
        )
        if rc != 0:
            return False
        cm = json.loads(cm_json)
        flowgent_yaml = (
            yaml.safe_load(cm.get("data", {}).get("flowgent.yaml", "")) or {}
        )
        flowgent_yaml.setdefault("mgmt", {}).setdefault("metrics", {}).update(
            {"enabled": True, "prometheus": True}
        )
        flowgent_yaml["mgmt"].setdefault("otel", {})["sample_rate"] = 1.0
        flowgent_yaml.setdefault("mgmt", {}).setdefault("otel", {})[
            "endpoint"
        ] = f"{release}-jaeger.{namespace}.svc.cluster.local:4318"
        flowgent_yaml.setdefault("messager", {}).setdefault("mqtt", {})[
            "broker"
        ] = f"tcp://{release}-emqx.{namespace}.svc.cluster.local:1883"
        runtime = flowgent_yaml.setdefault("runtime", {})
        runtime[
            "api_server_url"
        ] = f"http://{release}-apiserver.{namespace}.svc.cluster.local:9990"
        runtime["system_namespace"] = namespace
        runtime["k8s_namespace"] = namespace
        runtime.setdefault("namespace", {})["default_namespace"] = TENANT_NAMESPACE
        runtime["jm_image"] = FLOWGENT_IMAGE
        runtime["tm_image"] = FLOWGENT_IMAGE
        sandbox_deploy = flowgent_yaml.setdefault("sandbox", {}).setdefault(
            "deployment", {}
        )
        sandbox_deploy["image"] = FLOWGENT_IMAGE
        base_labels = cm.get("metadata", {}).get("labels", {})

        for dest_ns in (namespace, workload_ns):
            dest_cm = copy.deepcopy(cm)
            dest_yaml = copy.deepcopy(flowgent_yaml)
            dest_runtime = dest_yaml.setdefault("runtime", {})
            dest_runtime["system_namespace"] = namespace
            dest_runtime["k8s_namespace"] = dest_ns
            dest_cm.setdefault("data", {})["flowgent.yaml"] = yaml.safe_dump(
                dest_yaml, sort_keys=False
            )
            dest_cm["metadata"] = {
                "name": f"{release}-config",
                "namespace": dest_ns,
                "labels": base_labels,
            }
            dest_cm.pop("status", None)
            apply_cm = subprocess.run(
                ["kubectl", "apply", "-f", "-"],
                input=json.dumps(dest_cm),
                capture_output=True,
                text=True,
                timeout=30,
            )
            if apply_cm.returncode != 0:
                print(
                    f"  ERROR: apply configmap failed for {dest_ns}: {apply_cm.stderr[:200]}"
                )
                return False
        print(f"  Workload config ready: {workload_ns}/{release}-config")
        return True

    @staticmethod
    def telemetry_profile() -> str:
        """Apply E2E observability settings to the shared production template."""
        profile = yaml.safe_load((Path(HELM_CHART) / "values.yaml").read_text())[
            "runtime"
        ]["flowgent-config"]
        override = yaml.safe_load(
            (config.USE_CASE_DIR / "deploy/flowgent/config/telemetry.yaml").read_text()
        )["mgmt"]
        profile = profile.replace(
            "  metrics:\n    enabled: false",
            "  metrics:\n    enabled: "
            + str(override["metrics"]["enabled"]).lower()
            + "\n    prometheus: "
            + str(override["metrics"]["prometheus"]).lower(),
        )
        profile = re.sub(
            r"(?m)^    sample_rate: .*",
            "    sample_rate: " + str(override["otel"]["sample_rate"]),
            profile,
        )
        return profile

    @staticmethod
    def helm_install_or_upgrade(release, namespace, authguard=None):
        print("\n-- Full redeploy Flowgent Helm chart --")
        print(f"  Release: {release}, Namespace: {namespace}")
        print(f"  Chart:   {HELM_CHART}")

        if not os.path.isdir(HELM_CHART):
            print(f"  ERROR: Helm chart not found: {HELM_CHART}")
            return False

        # Stop dynamically created workers before reconciling their controllers.
        # The Helm releases themselves are upgraded in place, preserving the
        # middleware lifecycle and retained acceptance state.
        FlowgentRuntime._cleanup_runtime_resources(namespace)
        FlowgentRuntime._ensure_namespace(namespace, "flowgent")

        # Prepare the locally built core image before installing its runtime.
        from verifier.infra._kubernetes import KubernetesImageManager

        if not KubernetesImageManager.import_core():
            return False

        runtime_env = FlowgentRuntime._runtime_env(namespace, release)
        from verifier.infra._authguard import (
            ADAPTER_SECRET,
            APPLICATION_HOST,
            BROWSER_HOST,
            GATEWAY_NAME,
            AuthGuardDeployer,
        )
        from verifier.infra._postgres import PgvectorRuntime
        from verifier.infra._certificates import CertificateRuntime

        pg_host = PgvectorRuntime.service_fqdn()
        pg_port = "5432"
        pg_user = os.getenv("FLOWGENT_PG_USER", "test")
        pg_password = os.getenv("FLOWGENT_PG_PASSWORD", "test")
        authguard = authguard or AuthGuardDeployer(
            VerificationContext(0, False, DEFAULT_TIMEOUT, False, namespace, release),
            pg_host=pg_host,
            pg_port=pg_port,
            pg_user=pg_user,
            pg_password=pg_password,
        )
        try:
            authguard.deploy()
        except Exception as exc:
            print(f"  ERROR: preparing AuthGuard E2E failed: {exc}")
            return False

        # The Controller resolves persisted LLM/MCP secret references during
        # startup.  Its existing runtime credential Secret therefore has to
        # precede Helm, not be created only after the Controller rollout.
        if not FlowgentRuntime._ensure_runtime_credential_secret([namespace]):
            return False

        # UI remains unreferenced while AuthGuard images and identity services are
        # prepared. Refresh it immediately before Helm creates the UI pod so the
        # node runtime's image GC cannot remove it on a disk-constrained host.
        if not KubernetesImageManager.import_web():
            return False

        core_repository, core_tag = E2EImagesDefinitions.parts("flowgent")
        web_repository, web_tag = E2EImagesDefinitions.parts("flowgent-web")
        cmd = [
            "upgrade",
            "--install",
            release,
            HELM_CHART,
            "-n",
            namespace,
            "--create-namespace",
            "--timeout",
            "300s",
            "--wait",
            "--set",
            "application.enabled=true",
            "--set",
            "prometheus.name=prometheus",
            "--set",
            "authguard-middleware.enabled=false",
            "--set",
            "authguard-middleware.adapter.enabled=true",
            "--set",
            f"authguard-middleware.adapter.existingSecret={ADAPTER_SECRET}",
            "--set",
            f"global.image.repository={core_repository}",
            "--set",
            f"global.image.tag={core_tag}",
            "--set",
            "global.image.pullPolicy=IfNotPresent",
            "--set",
            f"web.image.repository={web_repository}",
            "--set",
            f"web.image.tag={web_tag}",
            "--set",
            "web.image.pullPolicy=IfNotPresent",
            "--set",
            f"runtime.systemNamespace={namespace}",
            "--set",
            f"runtime.namespace.defaultNamespace={TENANT_NAMESPACE}",
            "--set",
            f"runtime.namespace.namespacePrefix={WORKLOAD_NAMESPACE_PREFIX}",
            "--set",
            "runtime.resourceOwner=flowgent",
            "--set",
            f"runtime.credentialEnvSecret={RUNTIME_CREDENTIAL_SECRET}",
            # This isolated profile coexists with the adjacent AuthGuard E2E on a
            # single 4-core K8s node.  Lower requests preserve scheduler headroom;
            # ordinary component limits remain unchanged.
            "--set-string",
            "apiserver.resources.requests.cpu=50m",
            "--set-string",
            "a2a.resources.requests.cpu=50m",
            "--set-string",
            "controller.resources.requests.cpu=50m",
            "--set-string",
            "notifier.resources.requests.cpu=50m",
            "--set-string",
            "jaeger.resources.requests.cpu=50m",
            "--set-string",
            "jaeger.resources.requests.memory=64Mi",
            "--set-string",
            "runtime.session.jobmanager.resources.requests.cpu=50m",
            "--set-string",
            "runtime.session.taskmanager.resources.limits.cpu=50m",
            "--set-string",
            "runtime.session.taskmanager.resources.limits.memory=256Mi",
            "--set-string",
            "runtime.session.sandbox.resources.limits.cpu=50m",
            "--set-string",
            "runtime.session.sandbox.resources.limits.memory=256Mi",
            # Bound lightweight application workers so another isolated E2E
            # project can share the existing 8-GiB development node.
            "--set-string",
            "runtime.application.jobmanager.resources.limits.memory=128Mi",
            "--set-string",
            "runtime.application.taskmanager.resources.limits.memory=256Mi",
            "--set-string",
            "runtime.application.sandbox.resources.limits.memory=256Mi",
            "--set",
            "sandbox.minReplicas=0",
            # Keep one application sandbox warm in this retained acceptance
            # environment.  The full verifier must be able to observe the real
            # pod before the short sandbox task scales back to zero.
            "--set",
            "runtime.application.sandbox.minReplicas=1",
            "--set",
            "storage.type=POSTGRE",
            "--set-string",
            f"storage.postgres.dsn={runtime_env['FLOWGENT__STORAGE__POSTGRES__DSN']}",
            "--set-string",
            f"storage.postgres.schema={config.PG_SCHEMA}",
            "--set",
            "postgresql.enabled=false",
            "--set",
            "emqx.enabled=true",
            "--set-string",
            f"emqx.image={E2EImagesDefinitions.get('emqx')}",
            "--set-string",
            f"emqx.erlangFlags={os.getenv('E2E_EMQX_ERL_AFLAGS', '')}",
            "--set",
            "redis.enabled=false",
            "--set",
            "apiserver.replicas=1",
            # The Web NodePort is diagnostic-only and must never forward to the
            # unauthenticated trusted listener. Public traffic enters through
            # Envoy; direct Web access still fails closed in the Go adapter.
            "--set-string",
            f"web.apiUpstream=https://{release}-apiserver.{namespace}.svc.cluster.local:9999",
            "--set",
            "controller.replicas=1",
            "--set",
            "notifier.replicas=1",
            "--set",
            "a2a.enabled=true",
            "--set",
            "a2a.replicas=2",
            "--set",
            "a2a.service.nodePort=31992",
            "--set",
            "web.service.nodePort=31080",
            "--set",
            "controller.serviceAccount.name=flowgent-controller",
            "--set",
            f"controller.rbac.clusterRoleName={config.RESOURCE_PREFIX}-controller-cluster",
            "--set",
            "apiserver.route.enabled=true",
            "--set",
            f"apiserver.route.name={release}-api",
            "--set",
            f"apiserver.route.gatewayName={GATEWAY_NAME}",
            "--set",
            f"apiserver.route.gatewayNamespace={config.AUTHGUARD_NAMESPACE}",
            "--set",
            "apiserver.route.sectionName=https",
            "--set",
            f"apiserver.route.hostnames[0]={APPLICATION_HOST}",
            "--set",
            f"apiserver.route.hostnames[1]={BROWSER_HOST}",
            "--set-string",
            "apiserver.route.path=/api/",
            "--set",
            "web.route.enabled=true",
            "--set",
            f"web.route.name={release}-web",
            "--set",
            f"web.route.gatewayName={GATEWAY_NAME}",
            "--set",
            f"web.route.gatewayNamespace={config.AUTHGUARD_NAMESPACE}",
            "--set",
            "web.route.sectionName=https",
            "--set",
            f"web.route.hostnames[0]={APPLICATION_HOST}",
            "--set",
            f"web.route.hostnames[1]={BROWSER_HOST}",
            "--set",
            "wallet.enabled=false",
        ]
        cmd.extend(
            [
                "--post-renderer",
                str(config.USE_CASE_DIR / "verifier/infra/_gateway_post_renderer.py"),
            ]
        )
        cmd.extend([
            "--set", "application.tls.enabled=true",
            "--set", f"global.pki.issuerRef.name={CertificateRuntime.ISSUER}",
            "--set", "global.pki.issuerRef.kind=ClusterIssuer",
            "--set", "global.pki.issuerRef.group=cert-manager.io",
        ])
        CertificateRuntime.prepare(release, namespace, {
            "application": {"tls": {"enabled": True}},
            "global": {"pki": {"issuerRef": {
                "name": CertificateRuntime.ISSUER, "kind": "ClusterIssuer", "group": "cert-manager.io"}}},
        })
        profile = FlowgentRuntime.telemetry_profile()
        with E2EProcessHelper.private_file(
            json.dumps({"runtime": {"flowgent-config": profile}})
        ) as values_file:
            cmd.extend(["-f", str(values_file)])
            rc, _ = FlowgentRuntime._run_sensitive(
                ["helm"] + cmd,
                f"helm upgrade --install {release} {HELM_CHART} -n {namespace} "
                "<sensitive values redacted>",
                timeout=600,
            )
        if rc != 0:
            return False
        # The apiserver initializes its lifecycle publisher once at startup.  Make
        # the broker ready before the runtime-env rollout starts the apiserver.
        rc, _ = FlowgentRuntime._kubectl(
            [
                "rollout",
                "status",
                f"deployment/{release}-emqx",
                "-n",
                namespace,
                "--timeout=300s",
            ],
            timeout=330,
        )
        if rc != 0:
            return False
        with E2EKubernetesDeployer.port_forward(
            namespace, f"service/{release}-emqx", 1883
        ) as port:
            if not FlowgentRuntime._wait_tcp(
                "127.0.0.1", port, "EMQX MQTT", timeout=120
            ):
                return False
        print("\n-- Applying runtime env to API server --")
        if not FlowgentRuntime._set_runtime_env(
            namespace, release, [f"{release}-apiserver"]
        ):
            return False
        if not FlowgentRuntime._wait_rollout(
            namespace, f"{release}-apiserver", DEFAULT_TIMEOUT
        ):
            return False
        if not FlowgentRuntime.health_check(namespace, release):
            return False

        print("\n-- Applying runtime env to dependent Helm deployments --")
        if not FlowgentRuntime._set_runtime_env(
            namespace,
            release,
            [
                f"{release}-controller",
                f"{release}-notifier",
                f"{release}-a2a",
                f"{release}-session-jobmanager",
            ],
        ):
            return False
        if not FlowgentRuntime._ensure_workload_configmap(namespace, release):
            return False
        if not FlowgentRuntime._ensure_runtime_credential_secret(
            [namespace, FlowgentRuntime._workload_namespace()]
        ):
            return False
        if not FlowgentRuntime._ensure_notification_receiver(
            config.MOCK_NOTIFICATION_NAMESPACE
        ):
            return False
        if not FlowgentRuntime._ensure_notification_channel(
            namespace, release, config.MOCK_NOTIFICATION_NAMESPACE
        ):
            return False
        if not FlowgentRuntime.wait_for_rollouts(namespace, release, DEFAULT_TIMEOUT):
            return False
        try:
            # The AgentGraph fixture is imported by the next pipeline step.  Establish
            # the real AuthN/edge policy contract here; scenario 14 performs the
            # resource-level SQL scope assertions after import.
            authguard.verify(resource_scope=False)
        except Exception as exc:
            print(f"  ERROR: AuthGuard E2E verification failed: {exc}")
            return False
        return True

    @staticmethod
    def _wait_rollout(namespace, deploy, timeout):
        rc, _ = FlowgentRuntime._kubectl(
            [
                "rollout",
                "status",
                f"deployment/{deploy}",
                "-n",
                namespace,
                f"--timeout={timeout}s",
            ],
            timeout=timeout + 30,
        )
        return rc == 0

    @staticmethod
    def wait_for_rollouts(namespace, release, timeout):
        print(f"\n-- Waiting for deployment rollouts (timeout={timeout}s) --")
        ok = True
        for deploy in (
            f"{release}-apiserver",
            f"{release}-web",
            f"{release}-controller",
            f"{release}-notifier",
            f"{release}-a2a",
            f"{release}-session-jobmanager",
            f"{release}-emqx",
            f"{release}-jaeger",
        ):
            ok = FlowgentRuntime._wait_rollout(namespace, deploy, timeout) and ok
        return ok

    @staticmethod
    def wait_for_pods(namespace, release, timeout):
        print(f"\n-- Waiting for pods (timeout={timeout}s) --")
        selector = f"app.kubernetes.io/instance={release}"
        deadline = time.time() + timeout

        while time.time() < deadline:
            result = subprocess.run(
                [
                    "kubectl",
                    "get",
                    "pods",
                    "-n",
                    namespace,
                    "-l",
                    selector,
                    "-o",
                    "json",
                ],
                capture_output=True,
                text=True,
                timeout=30,
            )
            if result.returncode != 0:
                print("  kubectl get pods failed, retrying...")
                time.sleep(10)
                continue

            try:
                pods = json.loads(result.stdout).get("items", [])
            except json.JSONDecodeError:
                print("  Failed to parse pod list, retrying...")
                time.sleep(10)
                continue

            if not pods:
                print(f"  No pods found yet with selector '{selector}'")
                time.sleep(10)
                continue

            all_ready = True
            for pod in pods:
                name = pod["metadata"]["name"]
                phase = pod.get("status", {}).get("phase", "Unknown")
                container_statuses = pod.get("status", {}).get("containerStatuses", [])
                ready = all(cs.get("ready", False) for cs in container_statuses)
                restarts = sum(cs.get("restartCount", 0) for cs in container_statuses)
                status = "OK" if ready else "NOT_READY"
                print(
                    f"    {name:<40} phase={phase:<12} ready={status:<10} restarts={restarts}"
                )
                if not ready and phase != "Succeeded":
                    all_ready = False

            if all_ready:
                print("  All pods Ready.")
                return True

            time.sleep(10)

        print(f"  ERROR: Timed out waiting for pods after {timeout}s")
        return False

    @staticmethod
    def health_check(namespace, release, timeout=60):
        print("\n-- Health check API server --")
        deadline = time.time() + timeout

        while time.time() < deadline:
            rc, out = E2EProcessHelper.legacy(
                [
                    "kubectl",
                    "get",
                    "pods",
                    "-n",
                    namespace,
                    "-l",
                    f"app.kubernetes.io/instance={release},app.kubernetes.io/component=apiserver",
                    "-o",
                    "jsonpath={.items[0].metadata.name}",
                ],
                timeout=15,
            )
            pod_name = out.strip()
            if not pod_name:
                print("  API server pod not found, retrying...")
                time.sleep(5)
                continue

            rc, _ = E2EProcessHelper.legacy(
                [
                    "kubectl",
                    "exec",
                    "-n",
                    namespace,
                    pod_name,
                    "--",
                    "curl",
                    "-fsS",
                    "--cacert",
                    "/run/secret/flowgent/tls/ca.crt",
                    "https://127.0.0.1:9999/_/healthz",
                ],
                timeout=15,
            )
            if rc == 0:
                print("  API server healthz: OK")
                return True
            print(f"  healthz returned {rc}, retrying...")
            time.sleep(5)

        print(f"  WARN: healthz check did not succeed within {timeout}s")
        return False


selected_kubeconfig = FlowgentRuntime._select_kubeconfig()
if selected_kubeconfig:
    os.environ["KUBECONFIG"] = selected_kubeconfig


class FlowgentDeployer(BaseDeployer):
    """Own the isolated Helm release and its AuthGuard middleware lifecycle."""

    component = "flowgent"

    def __init__(self, context: VerificationContext) -> None:
        super().__init__(context)
        if not context.namespace.startswith(f"{config.RESOURCE_PREFIX}-"):
            raise ValueError(
                f"Flowgent E2E namespace must start with {config.RESOURCE_PREFIX}-"
            )
        if context.release != "flowgent":
            raise ValueError(
                "Flowgent E2E release must use the production-style name 'flowgent'; "
                "the namespace owns environment isolation"
            )

    def configure(self) -> None:
        self.step(
            "configure runtime proxy allowlist",
            FlowgentRuntime.configure_runtime_proxy_env,
        )

    def deploy(self) -> None:
        self.configure()
        if not self.step(
            "install Flowgent and opt-in AuthGuard Helm dependencies",
            lambda: FlowgentRuntime.helm_install_or_upgrade(
                self.context.release, self.context.namespace
            ),
        ):
            raise RuntimeError("Flowgent Helm deployment failed")

    def verify(self) -> None:
        if not self.step(
            "wait for all Helm-owned pods",
            lambda: FlowgentRuntime.wait_for_pods(
                self.context.namespace,
                self.context.release,
                self.context.timeout_seconds,
            ),
        ):
            raise RuntimeError("Flowgent pods did not become ready")
        if not self.step(
            "verify Flowgent API health",
            lambda: FlowgentRuntime.health_check(
                self.context.namespace,
                self.context.release,
                min(self.context.timeout_seconds, 120),
            ),
        ):
            raise RuntimeError("Flowgent API health check failed")

    def cleanup(self) -> None:
        if not self.step(
            "remove isolated Flowgent Helm and namespace resources",
            lambda: FlowgentRuntime.cleanup_after_run(
                self.context.release, self.context.namespace
            ),
        ):
            raise RuntimeError("Flowgent E2E cleanup did not complete")
