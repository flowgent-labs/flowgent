"""Docker Compose implementation of the complete Flowgent E2E topology."""

from __future__ import annotations

import base64
import json
import os
import secrets
import ssl
import socket
import time
from pathlib import Path
from urllib import error, parse, request

import yaml
from verifier.infra import _authguard as authguard
from verifier.infra._fixture_tls import create_tls_directory
from util.constant import E2EOtherDefinitions as config
from util.docker import E2EDockerCleaner, E2EDockerDeployer
from util.images import E2EImagesDefinitions
from util.process import CommandResult, E2EProcessHelper

from verifier.context import BaseDeployer, VerificationContext

COMPOSE_FILES = tuple(
    path
    for path in sorted(config.USE_CASE_DIR.glob("deploy/*/docker-compose.yaml"))
    if not path.parent.name.startswith("sonarqube")
)
PROJECT_NAME = "e2e-flowgent-docker"
STATE_DIR = config.REPORTS_DIR / ".state" / "docker"
NATIVE_ACCEPTANCE_FILE = STATE_DIR / "password-acceptance.json"
DOCKER_EXTERNAL_API_PORT = 29998
DOCKER_MOCK_GITHUB_PORT = config.LOCAL_MOCK_GITHUB_PORT
DOCKER_WEB_PORT = 21080
DOCKER_NOTIFICATION_PORT = 21081
ROOTFUL_PODMAN_SOCKET = Path("/run/podman/podman.sock")


class DirectEndpoints:
    """Compose equivalent of Kubernetes port-forwards using fixed isolated ports."""

    def __init__(self, deployer: "FlowgentDockerDeployment") -> None:
        self.deployer = deployer

    def start(self) -> "DirectEndpoints":
        self.ensure()
        print("  Docker verification endpoints ready: API, A2A, EMQX, Jaeger")
        return self

    def ensure(self) -> None:
        self.deployer._probe_endpoints()

    def healthy(self) -> bool:
        try:
            self.deployer._probe_endpoints()
        except Exception:
            return False
        return True

    def stop(self) -> None:
        return None


class FlowgentDockerDeployment(BaseDeployer):
    """Deploy the same security-autonomy use case with Docker Compose."""

    backend = "docker"

    @staticmethod
    def _is_accessible_unix_socket(path: Path) -> bool:
        """Return whether an optional container socket is usable by this process."""
        try:
            return path.is_socket() and os.access(path, os.R_OK | os.W_OK)
        except OSError:
            return False

    def __init__(self, context: VerificationContext) -> None:
        super().__init__(context)
        runtime_environment = E2EDockerDeployer.detect()
        from verifier.infra._sonarqube import SonarQubeDeployer

        self.sonarqube = SonarQubeDeployer(context)
        self.environment = {
            **runtime_environment,
            **E2EImagesDefinitions.environment(),
            **self._compose_environment(),
            "FLOWGENT_E2E_CASE_DIR": str(config.USE_CASE_DIR),
        }
        from verifier.infra._sonar_scanner import SonarScannerRuntime

        self.environment.update(
            SonarScannerRuntime.configure_environment(
                context, self.environment["SONAR_SCANNER_API_TOKEN"]
            )
        )
        self._write_runtime_files()
        self.configure_client_environment()

    def _compose(
        self, *arguments: str, timeout_seconds: int | None = None
    ) -> CommandResult:
        result = E2EDockerDeployer.compose(
            COMPOSE_FILES,
            PROJECT_NAME,
            *arguments,
            environment=self.environment,
            timeout=timeout_seconds or self.context.timeout_seconds,
        )
        self.commands.append(result)
        if not result.passed:
            raise RuntimeError(
                f"Docker Compose command failed ({result.return_code}): {' '.join(arguments)}"
            )
        return result

    def deploy_sonarqube(self) -> None:
        self.sonarqube.deploy()
        self.sonarqube.verify()
        self.environment["SONARQUBE_TOKEN"] = os.environ.get("SONARQUBE_TOKEN", "")

    def reset_database(self) -> None:
        result = E2EDockerCleaner.clean(
            COMPOSE_FILES, PROJECT_NAME, environment=self.environment
        )
        self.commands.append(result)
        if result.passed:
            NATIVE_ACCEPTANCE_FILE.unlink(missing_ok=True)

    def build_images(self) -> None:
        build_environment = {
            "GOFLAGS": "-p=1",
            "GOMAXPROCS": "1",
            "GOGC": "50",
        }
        E2EImagesDefinitions.ensure_build_images()
        for target in ("build:core", "build:image:core", "build:image:web"):
            result = E2EProcessHelper.run(
                ("make", "-C", str(config.PROJECT_ROOT), target),
                cwd=config.PROJECT_ROOT,
                environment={
                    **build_environment,
                    **E2EImagesDefinitions.build_environment(
                        container=target != "build:core"
                    ),
                    "DOCKER_DEFAULT_PLATFORM": E2EImagesDefinitions.platform(
                        "flowgent" if target.endswith(":core") else "flowgent-web"
                    ),
                },
                timeout_seconds=1200,
            )
            self.commands.append(result)
            if not result.passed:
                raise RuntimeError(f"image build failed: {target}")
        self._prepare_authguard_images()

    def deploy(self) -> None:
        self._write_runtime_files()
        self._prepare_authguard_images()
        self._compose("up", "-d", "--no-build", "--remove-orphans", timeout_seconds=600)
        from verifier.infra._prometheus import PrometheusRuntime

        collector = PrometheusRuntime(self.context)
        try:
            collector.deploy()
        finally:
            collector.stop()

    def verify(self) -> None:
        status = self._compose("ps", "-a", timeout_seconds=30)
        if "Exit " in status.output:
            raise RuntimeError("one or more Docker E2E services exited during startup")
        self._wait_http(config.LOCAL_AUTHN_MGMT_PORT, "/readyz", timeout_seconds=180)
        self._wait_http(config.LOCAL_AUTHZ_MGMT_PORT, "/readyz", timeout_seconds=180)
        self._probe_endpoints()
        self.verify_authguard(resource_scope=False)

    def import_config(self) -> None:
        self._compose(
            "exec",
            "-T",
            "-e",
            f"FLOWGENT_E2E_AGENT_MODEL={self.environment['FLOWGENT_E2E_AGENT_MODEL']}",
            "flowgent",
            "/app/flowgent",
            "--config",
            "/etc/flowgent/e2e.yaml",
            "console",
            "import",
            "/e2e/config",
            timeout_seconds=90,
        )
        # The all-in-one runtime loads LLM/MCP registries during startup.  A
        # restart after import gives Compose the same ordering as Kubernetes,
        # where fresh JobManager Pods start after metadata is persisted.
        self._compose("restart", "flowgent", timeout_seconds=90)
        self._wait_http(config.LOCAL_API_PORT, "/_/healthz", timeout_seconds=90)
        self._ensure_notification_channel()

    def cleanup(self) -> None:
        self.commands.append(
            E2EDockerCleaner.clean(
                COMPOSE_FILES, PROJECT_NAME, environment=self.environment
            )
        )

    def tunnels(self) -> DirectEndpoints:
        return DirectEndpoints(self)

    def configure_client_environment(self) -> None:
        config.K8S_APISERVER_URL = f"http://127.0.0.1:{config.LOCAL_API_PORT}"
        config.K8S_A2A_URL = f"http://127.0.0.1:{config.LOCAL_A2A_PORT}"
        config.JAEGER_UI_URL = f"http://127.0.0.1:{config.LOCAL_JAEGER_PORT}"
        config.EMQX_HOST = "127.0.0.1"
        config.EMQX_PORT = config.LOCAL_MQTT_PORT
        config.PG_HOST = "127.0.0.1"
        config.PG_PORT = config.LOCAL_PG_PORT
        os.environ["FLOWGENT_E2E_DEPLOYER"] = "docker"
        os.environ[
            "FLOWGENT_E2E_PROXY_ALLOWLIST_ENTRY"
        ] = "http://host.docker.internal:8800"
        os.environ[
            "AUTHGUARD__AUTHZ__SCOPE_DELIVERY__DIRECT_CONTEXT_HMAC_KEY"
        ] = self.environment["AUTHGUARD_ACCESS_CONTEXT_HMAC_KEY"]
        os.environ["FLOWGENT_E2E_A2A_RESIGN_KEY"] = self.environment["AUTHGUARD_RESIGN_PRIVATE_KEY"]
        os.environ["FLOWGENT__STORAGE__TYPE"] = "POSTGRE"
        os.environ["FLOWGENT__STORAGE__POSTGRES__DSN"] = config.postgres_dsn()
        os.environ["FLOWGENT__STORAGE__POSTGRES__SCHEMA"] = config.PG_SCHEMA
        os.environ["FLOWGENT_E2E_NOTIFICATION_TOKEN"] = self.environment[
            "FLOWGENT_E2E_NOTIFICATION_TOKEN"
        ]
        # The host-side console verifier imports the same encrypted notification
        # resources as the in-container console. Use the deployment key without
        # logging or persisting it outside the existing mode-0600 state file.
        os.environ["FLOWGENT_NOTIFICATION_KEY_V1"] = self.environment[
            "FLOWGENT_NOTIFICATION_KEY_V1"
        ]
        os.environ[
            "FLOWGENT_E2E_NOTIFICATION_URL"
        ] = "http://notification-receiver:8080"

    def runtime_exec(self, command: tuple[str, ...]) -> CommandResult:
        return self._compose("exec", "-T", "flowgent", *command)

    def verify_authguard(self, *, resource_scope: bool = True) -> None:
        self._wait_http(config.LOCAL_AUTHZ_MGMT_PORT, "/readyz")
        token, principal_id = self._social_login()
        api_token = self.environment["AUTHGUARD_API_TOKEN"]
        row_token, row_reader = ("", None)
        if resource_scope:
            authguard.AuthGuardRuntime.ensure_row_scope_fixture(config.LOCAL_API_PORT)
            row_token, row_reader = authguard.AuthGuardRuntime._browser_login(
                config.LOCAL_AUTHN_PORT, credentials=(authguard.ROW_READER_USERNAME,
                                                     self.environment["AUTHGUARD_LDAP_BIND_PASSWORD"])
            )
        account = json.loads(NATIVE_ACCEPTANCE_FILE.read_text()) if NATIVE_ACCEPTANCE_FILE.is_file() else {}
        password_token, password_principal = authguard.AuthGuardRuntime.native_password_login(
            config.LOCAL_AUTHN_PORT, config.LOCAL_AUTHZ_API_PORT, api_token,
            account, self._persist_native_account,
        )
        authguard.AuthGuardRuntime._install_policy(
            config.LOCAL_AUTHZ_API_PORT, api_token, principal_id,
            row_reader_principal_id=row_reader, password_principal_id=password_principal,
        )
        self._verify_gateway(token, row_token=row_token)
        status, _, _ = authguard.AuthGuardRuntime._api(
            config.LOCAL_GATEWAY_PORT, f"/api/v1/{config.NAMESPACE_ID}/graphs",
            password_token, headers={"Host": authguard.APPLICATION_HOST},
        )
        if status != 200:
            raise RuntimeError(f"Docker password/TOTP session cannot access Flowgent: HTTP {status}")

    @staticmethod
    def _persist_native_account(account: dict) -> None:
        NATIVE_ACCEPTANCE_FILE.write_text(json.dumps(account) + "\n")
        NATIVE_ACCEPTANCE_FILE.chmod(0o600)

    def _verify_gateway(self, token: str, *, row_token: str) -> None:
        gateway = config.LOCAL_GATEWAY_PORT
        status, _, _ = authguard.AuthGuardRuntime._api(
            gateway, "/auth/login", "", headers={"Host": authguard.APPLICATION_HOST}
        )
        if status != 200:
            raise RuntimeError(f"Docker Hosted Login route failed: HTTP {status}")
        deadline = time.monotonic() + 20
        while True:
            status, _, graphs = authguard.AuthGuardRuntime._api(
                gateway,
                f"/api/v1/{config.NAMESPACE_ID}/graphs",
                token,
                headers={"Host": authguard.APPLICATION_HOST},
            )
            if status != 503 or time.monotonic() >= deadline:
                break
            # AuthZ publishes a new policy revision asynchronously. A freshly
            # bootstrapped Gateway can briefly report ext_authz unavailable
            # while that revision is materialized; retry only that transient
            # status and keep all authorization failures fail-closed.
            time.sleep(0.5)
        if status != 200:
            raise RuntimeError(f"Docker gateway authorization failed: HTTP {status}")
        if row_token:
            authguard.AuthGuardRuntime._verify_https_listener(gateway)
            authguard.AuthGuardRuntime._verify_https_redirect(config.LOCAL_GATEWAY_HTTP_PORT)
            status, _, graphs = authguard.AuthGuardRuntime._api(
                gateway, f"/api/v1/{config.NAMESPACE_ID}/graphs", row_token,
                headers={"Host": authguard.APPLICATION_HOST},
            )
            if status != 200:
                raise RuntimeError(f"Docker scoped graph collection returned HTTP {status}")
            items = graphs if isinstance(graphs, list) else graphs.get("items", [])
            if {item.get("name") for item in items} != {authguard.ROW_SCOPE_GRAPH}:
                raise RuntimeError("Docker AuthGuard graph list did not enforce the signed row scope")
            status, _, _ = authguard.AuthGuardRuntime._api(
                gateway,
                f"/api/v1/{config.NAMESPACE_ID}/agent-graphs/security-autonomy-fixer",
                row_token,
                headers={"Host": authguard.APPLICATION_HOST},
            )
            if status != 403:
                raise RuntimeError(f"Docker exact-resource DENY returned HTTP {status}")
        status, _, _ = authguard.AuthGuardRuntime._api(
            DOCKER_EXTERNAL_API_PORT,
            f"/api/v1/{config.NAMESPACE_ID}/graphs",
            "",
        )
        if status != 401:
            raise RuntimeError(
                f"Docker direct external API did not fail closed: HTTP {status}"
            )

    def _social_login(self) -> tuple[str, str]:
        return authguard.AuthGuardRuntime._browser_login(
            config.LOCAL_AUTHN_PORT, mock_port=DOCKER_MOCK_GITHUB_PORT
        )

    def _write_runtime_files(self) -> None:
        STATE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
        STATE_DIR.chmod(0o700)
        (STATE_DIR / "init.sql").write_text(
            'CREATE SCHEMA IF NOT EXISTS "e2e_flowgent" AUTHORIZATION test;\n'
            'CREATE SCHEMA IF NOT EXISTS "e2e_flowgent_authguard" AUTHORIZATION test;\n',
            encoding="utf-8",
        )
        (STATE_DIR / "ldap-config.cfg").write_text(
            authguard.AuthGuardRuntime._ldap_config(
                self.environment["AUTHGUARD_LDAP_BIND_PASSWORD"]
            ),
            encoding="utf-8",
        )
        ca_path = create_tls_directory(STATE_DIR / "tls", authguard.BROWSER_HOST)
        tls_context = ssl.create_default_context(cafile=str(ca_path))
        for port in (
            config.LOCAL_AUTHN_PORT,
            config.LOCAL_AUTHN_MGMT_PORT,
            config.LOCAL_AUTHZ_API_PORT,
            config.LOCAL_AUTHZ_MGMT_PORT,
            config.LOCAL_GATEWAY_PORT,
            DOCKER_EXTERNAL_API_PORT,
            DOCKER_MOCK_GITHUB_PORT,
        ):
            authguard.TLS_TUNNELS[port] = tls_context
        tls_root = "/run/flowgent-e2e/tls"
        envoy_document = yaml.safe_load(
            (config.CONFIG_DIR / "envoy/envoy.yaml").read_text()
        )
        resources = envoy_document["static_resources"]
        edge, redirect_listener = resources["listeners"]
        redirect_manager = redirect_listener["filter_chains"][0]["filters"][0]["typed_config"]
        redirect_manager["route_config"]["virtual_hosts"][0]["routes"][0]["redirect"]["port_redirect"] = config.LOCAL_GATEWAY_PORT
        chain = edge["filter_chains"][0]
        chain["transport_socket"] = {
            "name": "envoy.transport_sockets.tls",
            "typed_config": {
                "@type": "type.googleapis.com/envoy.extensions.transport_sockets.tls.v3.DownstreamTlsContext",
                "common_tls_context": {
                    "tls_certificates": [
                        {
                            "certificate_chain": {
                                "filename": f"{tls_root}/envoy/tls.crt"
                            },
                            "private_key": {"filename": f"{tls_root}/envoy/tls.key"},
                        }
                    ]
                },
            },
        }
        for cluster in resources["clusters"]:
            socket_address = cluster["load_assignment"]["endpoints"][0]["lb_endpoints"][
                0
            ]["endpoint"]["address"]["socket_address"]
            address = socket_address["address"]
            if cluster["name"] == "flowgent_web":
                socket_address["port_value"] = 8443
            cluster["transport_socket"] = {
                "name": "envoy.transport_sockets.tls",
                "typed_config": {
                    "@type": "type.googleapis.com/envoy.extensions.transport_sockets.tls.v3.UpstreamTlsContext",
                    "sni": address,
                    "common_tls_context": {
                        "validation_context": {
                            "trusted_ca": {"filename": f"{tls_root}/ca.crt"},
                            "match_typed_subject_alt_names": [
                                {"san_type": "DNS", "matcher": {"exact": address}},
                            ],
                        }
                    },
                },
            }
        filters = chain["filters"][0]["typed_config"]["http_filters"]
        jwt = next(
            item["typed_config"]
            for item in filters
            if item["name"] == "envoy.filters.http.jwt_authn"
        )
        provider = jwt["providers"]["authguard"]
        provider["issuer"] = authguard.AUTHN_ISSUER
        provider["remote_jwks"]["http_uri"][
            "uri"
        ] = "https://authguard-authn:8082/auth/oidc/jwks"
        (STATE_DIR / "envoy.yaml").write_text(
            yaml.safe_dump(envoy_document, sort_keys=False), encoding="utf-8"
        )
        (STATE_DIR / "web-tls.conf").write_text(
            "listen 8443 ssl;\nssl_certificate /etc/flowgent-edge/tls.crt;\n"
            "ssl_certificate_key /etc/flowgent-edge/tls.key;\n"
            "proxy_ssl_verify on;\nproxy_ssl_server_name on;\n"
            "proxy_ssl_trusted_certificate /etc/flowgent-api-ca/ca.crt;\n"
        )

        def encoded(value: str) -> str:
            return base64.b64encode(value.encode()).decode()

        canonical_key = self.environment["AUTHGUARD_SESSION_PRIVATE_KEY"]
        resign_key = self.environment["AUTHGUARD_RESIGN_PRIVATE_KEY"]
        roles = {
            "authn": {
                "AG_AUTHN_CANONICAL_TOKEN_PRIVATE_KEY_BASE64": encoded(canonical_key),
                "AG_AUTHN_OAUTH2_GITHUB_SECRET": authguard.GITHUB_CLIENT_SECRET,
                authguard.TOTP_KEY_ENV: self.environment[authguard.TOTP_KEY_ENV],
                "AG_AUTHN_OAUTH2_GITHUB_TLS_CA": encoded(ca_path.read_text()),
                "AG_AUTHN_LDAP_BIND_PASSWORD": self.environment[
                    "AUTHGUARD_LDAP_BIND_PASSWORD"
                ],
            },
            "authz": {
                "AG_AUTHZ_API_KEY": self.environment["AUTHGUARD_API_TOKEN"],
                "AG_AUTHN_RESIGN_PRIVATE_KEY_BASE64": encoded(resign_key),
                "AG_AUTHZ_CANONICAL_TOKEN_PUBLIC_KEY_BASE64": authguard.AuthGuardRuntime._encoded_public(
                    canonical_key
                ),
                "AG_AUTHZ_SCOPE_HMAC_KEY": self.environment[
                    "AUTHGUARD_ACCESS_CONTEXT_HMAC_KEY"
                ],
                "AG_AUTHZ_LDAP_BIND_PASSWORD": self.environment[
                    "AUTHGUARD_LDAP_BIND_PASSWORD"
                ],
            },
        }
        for role, values in roles.items():
            tls = ca_path.parent / f"authguard-{role}"
            values.update(
                {
                    "AG_RUNTIME_TLS_CERTIFICATE_BASE64": encoded(
                        (tls / "tls.crt").read_text()
                    ),
                    "AG_RUNTIME_TLS_PRIVATE_KEY_BASE64": encoded(
                        (tls / "tls.key").read_text()
                    ),
                    "AUTHGUARD__STORAGE__POSTGRES__PASSWORD": "test",
                    "AUTHGUARD__CACHE__REDIS__PASSWORD": self.environment[
                        "AUTHGUARD_REDIS_PASSWORD"
                    ],
                }
            )
            path = STATE_DIR / f"authguard-{role}.env"
            path.write_text(
                authguard.AuthGuardRuntime._role_payload(values), encoding="utf-8"
            )
            # The directory is private on the host. AuthGuard's non-root
            # container reads each file through its own read-only mount.
            path.chmod(0o644)
        (STATE_DIR / "authguard.yaml").write_text(
            authguard.AuthGuardRuntime.runtime_config(
                "",
                "postgres",
                "5432",
                "test",
                mock_url="https://mock-github:8080",
                ldap_url="ldap://ldap:389",
                redis_url="redis://authguard-redis-0:6379",
            ),
            encoding="utf-8",
        )

        flowgent_document = yaml.safe_load(
            config.CONSOLE_CFG.read_text(encoding="utf-8")
        )
        flowgent_document["authguard_adapter"].update(
            {
                "enabled": True,
                "application_id": "flowgent",
                "partition": "prod",
                "service": "flowgent",
                "region": "global",
                "tenant": "example-corp",
            }
        )
        flowgent_document["server"].update(
            {
                "tls_cert_file": "/etc/flowgent-edge/tls.crt",
                "tls_key_file": "/etc/flowgent-edge/tls.key",
            }
        )
        flowgent_document["storage"]["type"] = "POSTGRE"
        flowgent_document["storage"]["postgres"].update(
            {
                "dsn": "postgres://test:test@postgres:5432/flowgent?sslmode=disable&options=-csearch_path%3De2e_flowgent",
                "host": "postgres",
                "port": 5432,
                "database": "flowgent",
                "schema": "e2e_flowgent",
                "username": "test",
                "password": "test",
            }
        )
        flowgent_document["messager"] = {
            "type": "mqtt",
            "mqtt": {"broker": "tcp://emqx:1883", "client_id": "e2e-flowgent-docker"},
        }
        flowgent_document["mgmt"]["metrics"].update(
            {"enabled": True, "prometheus": True}
        )
        flowgent_document["mgmt"]["otel"]["sample_rate"] = 1.0
        flowgent_document["mgmt"]["otel"].update(
            {"endpoint": "http://jaeger:4318", "query_endpoint": "http://jaeger:16686"}
        )
        flowgent_document["runtime"].update(
            {
                "resource_owner": "e2e-flowgent-docker",
                "api_server_url": "http://127.0.0.1:9990",
                "system_namespace": "e2e-flowgent-docker",
                "k8s_namespace": "e2e-flowgent-docker",
            }
        )
        flowgent_document["runtime"]["namespace"] = {
            "default_namespace": config.NAMESPACE_ID,
            "namespace_prefix": "e2e-flowgent-docker-",
        }
        flowgent_document["sandbox"]["workspace"] = "/var/flowgent"
        flowgent_document["sandbox"]["deployment"]["enabled"] = False
        (STATE_DIR / "flowgent.yaml").write_text(
            yaml.safe_dump(flowgent_document, sort_keys=False), encoding="utf-8"
        )
        from verifier.infra._prometheus import PrometheusRuntime

        collector = PrometheusRuntime(self.context)
        directory = config.REPORTS_DIR / ".state/prometheus"
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "prometheus.yaml").write_text(
            yaml.safe_dump(collector.configuration(), sort_keys=False), encoding="utf-8"
        )

    def _compose_environment(self) -> dict[str, str]:
        STATE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
        STATE_DIR.chmod(0o700)
        secret_file = STATE_DIR / "secrets.json"
        compose_environment = dict(os.environ)
        # An unset hosted-runner proxy means direct access; loopback proxies
        # configured on a developer host must be reachable from the containers.
        proxy = os.getenv(
            "HTTPS_PROXY",
            "http://127.0.0.1:8800" if E2EImagesDefinitions.in_gfw() else "",
        )
        container_proxy = proxy
        parsed_proxy = parse.urlsplit(proxy)
        if parsed_proxy.hostname in {"localhost", "127.0.0.1", "::1"}:
            authority = "host.docker.internal" + (
                f":{parsed_proxy.port}" if parsed_proxy.port else ""
            )
            credentials, separator, _ = parsed_proxy.netloc.rpartition("@")
            container_proxy = parse.urlunsplit(
                parsed_proxy._replace(
                    netloc=(credentials + separator if separator else "") + authority,
                )
            )
        compose_environment.setdefault(
            "FLOWGENT_E2E_CONTAINER_HTTPS_PROXY",
            container_proxy,
        )
        # Keep the use-case fixtures backend-neutral: local developer shells
        # commonly expose GH_TOKEN while the MCP secret reference uses the
        # canonical GITHUB_TOKEN name.  Never persist either credential.
        if not compose_environment.get("GITHUB_TOKEN"):
            compose_environment["GITHUB_TOKEN"] = compose_environment.get(
                "GH_TOKEN", ""
            )
        if not compose_environment.get("DEEPSEEK_API_KEY_FLOWGENT"):
            compose_environment["DEEPSEEK_API_KEY_FLOWGENT"] = compose_environment.get(
                "DEEPSEEK_API_KEY", ""
            )
        if (
            "DOCKER_HOST" not in compose_environment
            and self._is_accessible_unix_socket(ROOTFUL_PODMAN_SOCKET)
        ):
            # `/usr/bin/docker` is a podman-remote wrapper on the E2E host.  Pin
            # Compose to that same API so it sees the images built/tagged by
            # build_images() instead of attempting to pull localhost/*.
            compose_environment["DOCKER_HOST"] = f"unix://{ROOTFUL_PODMAN_SOCKET}"
        if secret_file.is_file():
            persisted = json.loads(secret_file.read_text(encoding="utf-8"))
            changed = False
            for key in ("FLOWGENT_E2E_NOTIFICATION_TOKEN", "SONAR_SCANNER_API_TOKEN"):
                if key not in persisted:
                    persisted[key] = secrets.token_urlsafe(32)
                    changed = True
            if "AUTHGUARD_RESIGN_PRIVATE_KEY" not in persisted:
                persisted[
                    "AUTHGUARD_RESIGN_PRIVATE_KEY"
                ] = authguard.AuthGuardRuntime._session_key_and_jwks()[0]
                changed = True
            if authguard.TOTP_KEY_ENV not in persisted:
                persisted[authguard.TOTP_KEY_ENV] = base64.b64encode(secrets.token_bytes(32)).decode()
                changed = True
            if changed:
                secret_file.write_text(
                    json.dumps(persisted, indent=2) + "\n", encoding="utf-8"
                )
                secret_file.chmod(0o600)
            return self._authguard_environment(compose_environment, persisted)
        private_key, _ = authguard.AuthGuardRuntime._session_key_and_jwks()
        persisted = {
            "AUTHGUARD_REDIS_PASSWORD": secrets.token_urlsafe(32),
            "AUTHGUARD_LDAP_BIND_PASSWORD": secrets.token_urlsafe(32),
            "AUTHGUARD_ACCESS_CONTEXT_HMAC_KEY": secrets.token_urlsafe(48),
            "AUTHGUARD_API_TOKEN": secrets.token_urlsafe(48),
            "AUTHGUARD_SESSION_PRIVATE_KEY": private_key,
            authguard.TOTP_KEY_ENV: base64.b64encode(secrets.token_bytes(32)).decode(),
            "AUTHGUARD_RESIGN_PRIVATE_KEY": authguard.AuthGuardRuntime._session_key_and_jwks()[
                0
            ],
            "FLOWGENT_NOTIFICATION_KEY_V1": base64.b64encode(os.urandom(32)).decode(),
            "FLOWGENT_E2E_NOTIFICATION_TOKEN": secrets.token_urlsafe(32),
            "SONAR_SCANNER_API_TOKEN": secrets.token_urlsafe(32),
            "HTTPS_PROXY": proxy,
        }
        secret_file.write_text(json.dumps(persisted, indent=2) + "\n", encoding="utf-8")
        secret_file.chmod(0o600)
        return self._authguard_environment(compose_environment, persisted)

    @staticmethod
    def _authguard_environment(environment, persisted):
        return {
            **environment,
            **persisted,
            "FLOWGENT_E2E_AUTHGUARD_ISSUER": authguard.AUTHN_ISSUER,
            "AUTHGUARD_TOKEN_PUBLIC_KEY_BASE64": authguard.AuthGuardRuntime._encoded_public(
                persisted["AUTHGUARD_RESIGN_PRIVATE_KEY"]
            ),
        }

    def _prepare_authguard_images(self) -> None:
        from ._kubernetes import (
            AUTHGUARD_IMAGE,
            AUTHGUARD_SOURCE_IMAGE,
            AUTHGUARD_WEB_IMAGE,
            AUTHGUARD_WEB_SOURCE_IMAGE,
        )

        for source, target in (
            (AUTHGUARD_SOURCE_IMAGE, AUTHGUARD_IMAGE),
            (AUTHGUARD_WEB_SOURCE_IMAGE, AUTHGUARD_WEB_IMAGE),
        ):
            E2EImagesDefinitions.ensure_local(source)
            tag = E2EProcessHelper.run(
                ("docker", "tag", source, target), timeout_seconds=30
            )
            if not tag.passed:
                raise RuntimeError(f"failed to tag Docker E2E image: {target}")

    def _ensure_notification_channel(self) -> None:
        endpoint = (
            f"http://127.0.0.1:{config.LOCAL_API_PORT}/api/v1/"
            f"{config.NAMESPACE_ID}/notifications/channels"
        )
        with request.urlopen(endpoint, timeout=10) as response:
            channels = json.loads(response.read()).get("items", [])
        for channel in channels:
            if channel.get("name") != "security-autonomy-alerts" or not channel.get(
                "id"
            ):
                continue
            delete = request.Request(f"{endpoint}/{channel['id']}", method="DELETE")
            with request.urlopen(delete, timeout=10):
                pass
        body = json.dumps(
            {
                "name": "security-autonomy-alerts",
                "provider": "webhook",
                "enabled": True,
                "config": {
                    "url": "http://notification-receiver:8080",
                    "headers": {
                        "Authorization": (
                            "Bearer "
                            + self.environment["FLOWGENT_E2E_NOTIFICATION_TOKEN"]
                        )
                    },
                },
            }
        ).encode()
        create = request.Request(
            endpoint,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with request.urlopen(create, timeout=10) as response:
            if response.status not in (200, 201):
                raise RuntimeError(
                    f"Docker notification channel returned HTTP {response.status}"
                )

    def _probe_endpoints(self) -> None:
        for port in (
            config.LOCAL_MQTT_PORT,
            config.LOCAL_API_PORT,
            config.LOCAL_A2A_PORT,
        ):
            with socket.create_connection(("127.0.0.1", port), timeout=3):
                pass
        for port, path in (
            (config.LOCAL_API_PORT, "/_/healthz"),
            (config.LOCAL_A2A_PORT, "/_/healthz"),
            (config.LOCAL_JAEGER_PORT, "/api/services"),
            (DOCKER_WEB_PORT, "/healthz"),
            (DOCKER_NOTIFICATION_PORT, "/healthz"),
        ):
            self._wait_http(port, path, timeout_seconds=180)

    @staticmethod
    def _wait_http(port: int, path: str, timeout_seconds: int = 60) -> None:
        deadline = time.monotonic() + timeout_seconds
        last_error: Exception | None = None
        while time.monotonic() < deadline:
            try:
                with request.urlopen(
                    authguard.AuthGuardRuntime._tunnel_url(port, path), timeout=3,
                    context=authguard.TLS_TUNNELS.get(port)
                ) as response:
                    if response.status == 200:
                        return
            except Exception as failure:
                last_error = failure
            time.sleep(1)
        raise RuntimeError(
            f"HTTP endpoint did not become ready: {port}{path}: {last_error}"
        )
