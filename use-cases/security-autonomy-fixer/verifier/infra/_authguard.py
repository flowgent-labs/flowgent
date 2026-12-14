"""Isolated AuthGuard + LDAP + GitHub OAuth integration for Flowgent E2E."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import subprocess
import time
from urllib import error, parse, request
from http.cookies import SimpleCookie
import uuid

import yaml
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from util.constant import E2EOtherDefinitions as config
from util.images import E2EImagesDefinitions
from util.kubernetes import E2EKubernetesDeployer
from util.process import E2EProcessHelper
from verifier.context import BaseDeployer, VerificationContext
from verifier.infra._certificates import CertificateRuntime
from verifier.infra._account import next_totp, totp
from verifier.infra._kubernetes import (
    AUTHGUARD_IMAGE,
    AUTHGUARD_WEB_IMAGE,
    KubernetesImageManager,
)

LDAP_IMAGE = E2EImagesDefinitions.get("ldap")
AUTH_SECRET = "authguard-secrets"
ADAPTER_SECRET = "authguard-adapter"
ACCEPTANCE_SECRET = "acceptance-credentials"
AUTHGUARD_NAME = "authguard"
ACCEPTANCE_USERNAME = "flowgent-admin"
ACCEPTANCE_DISPLAY_NAME = "Flowgent Acceptance Administrator"
LDAP_NAME = "ldap"
MOCK_GITHUB_NAME = "mock-github"
GATEWAY_NAME = "flowgent-gateway"
# GatewayClass is cluster-scoped, so namespace isolation cannot protect it.
GATEWAY_CLASS = f"{config.RESOURCE_PREFIX}-gateway"
GATEWAY_CONTROLLER = (
    f"flowgent.authguard.io/{config.RESOURCE_PREFIX}-gateway-controller"
)
ENVOY_GATEWAY_NAME = os.getenv("FLOWGENT_E2E_ENVOY_GATEWAY_NAME", "envoy-gateway")
ENVOY_DATA_PLANE_NAME = os.getenv("FLOWGENT_E2E_ENVOY_NAME", "envoy")
# Keep the LoadBalancer listener clear of both the adjacent AuthGuard E2E's
# port 80 and this use case's host-side SonarQube MCP bridge on port 18080.
GATEWAY_HTTP_PORT = 28080
GATEWAY_LISTENER_PORT = 28443
# The retained E2E release is also the human acceptance environment. Keep its
# real HTTPS host in the generated AuthGuard Application and Gateway routes;
# localhost remains a second, explicit host solely for the automated browser
# tunnel used by the verifier matrix.
APPLICATION_HOST = (
    os.getenv("FLOWGENT_E2E_APPLICATION_HOST", "flowgent.wl4g.com").strip().lower()
)
BROWSER_HOST = os.getenv("FLOWGENT_E2E_BROWSER_HOST", "localhost").strip().lower()
for host_variable, host_value in (
    ("FLOWGENT_E2E_APPLICATION_HOST", APPLICATION_HOST),
    ("FLOWGENT_E2E_BROWSER_HOST", BROWSER_HOST),
):
    if not host_value or "://" in host_value or "/" in host_value:
        raise ValueError(f"{host_variable} must be a DNS host without scheme or path")
APPLICATION_DISPLAY_NAME = "Flowgent Security Autonomy Fixer"
AUTHN_ISSUER = f"https://{BROWSER_HOST}:{config.LOCAL_GATEWAY_PORT}"
AUDIENCE = "flowgent"
DEFAULT_AUTHGUARD_DATABASE = "flowgent"
AUTHGUARD_SCHEMA = "e2e_flowgent_authguard"
AUTHGUARD_REDIS_NAME = "authguard-redis"
GITHUB_CLIENT_ID = "e2e-flowgent-github"
GITHUB_CLIENT_SECRET = "e2e-flowgent-github-secret"
MOCK_GITHUB_SCRIPT = (
    config.USE_CASE_DIR / "deploy" / "mock-github-service" / "source" / "server.py"
)


class AuthGuardRuntime:
    """Class-owned operations for authguard."""

    @staticmethod
    def _postgres_database() -> str:
        database = os.getenv("FLOWGENT_PG_DATABASE", DEFAULT_AUTHGUARD_DATABASE).strip()
        if not database:
            raise ValueError("FLOWGENT_PG_DATABASE must not be empty")
        return database

    @staticmethod
    def _b64url(value: int) -> str:
        raw = value.to_bytes((value.bit_length() + 7) // 8, "big")
        return base64.urlsafe_b64encode(raw).decode().rstrip("=")

    @staticmethod
    def _session_key_and_jwks() -> tuple[str, str]:
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem = key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode()
        public = key.public_key().public_numbers()
        thumbprint = json.dumps(
            {
                "e": AuthGuardRuntime._b64url(public.e),
                "kty": "RSA",
                "n": AuthGuardRuntime._b64url(public.n),
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        key_id = (
            base64.urlsafe_b64encode(hashlib.sha256(thumbprint.encode()).digest())
            .decode()
            .rstrip("=")
        )
        jwks = {
            "keys": [
                {
                    "kty": "RSA",
                    "use": "sig",
                    "alg": "RS256",
                    "kid": key_id,
                    "n": AuthGuardRuntime._b64url(public.n),
                    "e": AuthGuardRuntime._b64url(public.e),
                }
            ]
        }
        return pem, json.dumps(jwks, separators=(",", ":"))

    @staticmethod
    def _apply(manifest: dict) -> None:
        E2EKubernetesDeployer.apply(manifest)

    @staticmethod
    def _ensure_namespace(namespace: str, component: str) -> None:
        if not namespace.startswith(f"{config.RESOURCE_PREFIX}-"):
            raise ValueError(
                f"E2E namespace must start with {config.RESOURCE_PREFIX}-: {namespace}"
            )
        AuthGuardRuntime._apply(
            {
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
        )

    @staticmethod
    def _existing_secret_data(namespace: str, name: str) -> dict[str, str]:
        result = subprocess.run(
            ["kubectl", "get", "secret", name, "-n", namespace, "-o", "json"],
            capture_output=True,
            text=True,
            timeout=20,
        )
        if result.returncode != 0:
            return {}
        encoded = json.loads(result.stdout).get("data", {})
        return {key: base64.b64decode(value).decode() for key, value in encoded.items()}

    @staticmethod
    def _ensure_acceptance_credentials(namespace: str) -> tuple[str, str]:
        existing = AuthGuardRuntime._existing_secret_data(namespace, ACCEPTANCE_SECRET)
        username = (
            existing.get("username")
            or os.getenv(
                "FLOWGENT_E2E_ACCEPTANCE_USERNAME", ACCEPTANCE_USERNAME
            ).strip()
        )
        password = (
            existing.get("password")
            or os.getenv("FLOWGENT_E2E_ACCEPTANCE_PASSWORD", "").strip()
            or secrets.token_urlsafe(24)
        )
        display_name = existing.get("display-name") or ACCEPTANCE_DISPLAY_NAME
        if not username or len(username) > 320:
            raise ValueError("FLOWGENT_E2E_ACCEPTANCE_USERNAME must be 1-320 bytes")
        if len(password) < 12:
            raise ValueError(
                "FLOWGENT_E2E_ACCEPTANCE_PASSWORD must be at least 12 characters"
            )
        if not {"username", "password", "display-name"}.issubset(existing):
            AuthGuardRuntime._apply(
                {
                    "apiVersion": "v1",
                    "kind": "Secret",
                    "metadata": {
                        "name": ACCEPTANCE_SECRET,
                        "namespace": namespace,
                        "labels": {"flowgent.io/e2e-owner": config.RESOURCE_PREFIX},
                    },
                    "type": "Opaque",
                    "stringData": {
                        "username": username,
                        "password": password,
                        "display-name": display_name,
                    },
                }
            )
            print(
                f"  Acceptance credentials ready: {namespace}/{ACCEPTANCE_SECRET} "
                "(password redacted)"
            )
        else:
            print(
                f"  Reusing acceptance credentials: {namespace}/{ACCEPTANCE_SECRET} "
                "(password redacted)"
            )
        email = existing.get("email") or (
            username if "@" in username else f"{username}@{APPLICATION_HOST}"
        )
        if "email" not in existing:
            AuthGuardRuntime._apply_secret(
                namespace, ACCEPTANCE_SECRET, {"email": email}
            )
        return email, password

    @staticmethod
    def _ldap_config(bind_password: str) -> str:
        password_hash = hashlib.sha256(bind_password.encode()).hexdigest()
        directory = yaml.safe_load(
            (
                config.USE_CASE_DIR / "deploy/mock-ldap-service/source/directory.yaml"
            ).read_text()
        )
        users = directory["users"]
        blocks = [
            '[ldap]\n  enabled = true\n  listen = "0.0.0.0:389"',
            "[ldaps]\n  enabled = false",
            "[behaviors]\n  IgnoreCapabilities = true",
            '[backend]\n  datastore = "config"\n  baseDN = "dc=example,dc=org"\n  nameformat = "cn"\n  groupformat = "ou"',
        ]
        for name, display, uid, gid, department in users:
            blocks.append(
                "\n".join(
                    [
                        "[[users]]",
                        f'  name = "{name}"',
                        f'  givenname = "{display}"',
                        '  sn = "Example Corp"',
                        f'  mail = "{name}@example-corp.example"',
                        f"  uidnumber = {uid}",
                        f"  primarygroup = {gid}",
                        f'  passsha256 = "{password_hash}"',
                        f"  othergroups = [{gid}]",
                        "  [[users.customattributes]]",
                        f'    displayName = ["{display}"]',
                        f'    department = ["{department}"]',
                    ]
                )
            )
        groups = directory["groups"]
        for name, gid, description in groups:
            blocks.append(
                "\n".join(
                    [
                        "[[groups]]",
                        f'  name = "{name}"',
                        f"  gidnumber = {gid}",
                        f'  description = "{description}"',
                    ]
                )
            )
        return "\n\n".join(blocks) + "\n"

    @staticmethod
    def _ensure_secret(namespace: str) -> tuple[str, str]:
        data = AuthGuardRuntime._existing_secret_data(namespace, AUTH_SECRET)
        private_key, jwks = AuthGuardRuntime._session_key_and_jwks()
        resign_key, _ = AuthGuardRuntime._session_key_and_jwks()
        defaults = {
            "AUTHGUARD_GITHUB_CLIENT_SECRET": GITHUB_CLIENT_SECRET,
            "AUTHGUARD_LDAP_BIND_PASSWORD": secrets.token_urlsafe(36),
            "AUTHGUARD__STORAGE__POSTGRES__PASSWORD": os.getenv(
                "FLOWGENT_PG_PASSWORD", "test"
            ),
            "AUTHGUARD__CACHE__REDIS__PASSWORD": secrets.token_urlsafe(36),
            "AUTHGUARD__AUTHZ__API__TOKEN": secrets.token_urlsafe(48),
            "AUTHGUARD_ACCESS_CONTEXT_HMAC_KEY": secrets.token_urlsafe(48),
            "AUTHGUARD_AUTHN_SESSION_PRIVATE_KEY": private_key,
            "AUTHGUARD_AUTHN_SESSION_JWKS": jwks,
            "AUTHGUARD_RESIGN_PRIVATE_KEY_BASE64": base64.b64encode(
                resign_key.encode()
            ).decode(),
            "AUTHGUARD_PASSWORD_TOTP_KEY_BASE64": base64.b64encode(
                secrets.token_bytes(32)
            ).decode(),
        }
        for key, value in defaults.items():
            data.setdefault(key, value)
        key = serialization.load_pem_private_key(
            base64.b64decode(data["AUTHGUARD_RESIGN_PRIVATE_KEY_BASE64"]), password=None
        )
        data["AUTHGUARD_TOKEN_PUBLIC_KEY_BASE64"] = base64.b64encode(
            key.public_key().public_bytes(
                serialization.Encoding.PEM,
                serialization.PublicFormat.SubjectPublicKeyInfo,
            )
        ).decode()
        AuthGuardRuntime._apply_secret(namespace, AUTH_SECRET, data)
        shared = {
            name: data[name]
            for name in (
                "AUTHGUARD__STORAGE__POSTGRES__PASSWORD",
                "AUTHGUARD__CACHE__REDIS__PASSWORD",
            )
        }
        authn = {
            **shared,
            "AG_AUTHN_CANONICAL_TOKEN_PRIVATE_KEY_BASE64": base64.b64encode(
                data["AUTHGUARD_AUTHN_SESSION_PRIVATE_KEY"].encode()
            ).decode(),
            "AG_AUTHN_OAUTH2_GITHUB_SECRET": data["AUTHGUARD_GITHUB_CLIENT_SECRET"],
            "AG_AUTHN_PASSWORD_TOTP_KEY_BASE64": data[
                "AUTHGUARD_PASSWORD_TOTP_KEY_BASE64"
            ],
        }
        authz = {
            **shared,
            "AG_AUTHZ_API_KEY": data["AUTHGUARD__AUTHZ__API__TOKEN"],
            "AG_AUTHZ_SCOPE_CONTEXT_HMAC_KEY": data[
                "AUTHGUARD_ACCESS_CONTEXT_HMAC_KEY"
            ],
            "AG_AUTHZ_LDAP_BIND_PASSWORD": data["AUTHGUARD_LDAP_BIND_PASSWORD"],
            "AG_AUTHN_RESIGN_PRIVATE_KEY_BASE64": data[
                "AUTHGUARD_RESIGN_PRIVATE_KEY_BASE64"
            ],
        }
        for role, payload in (("authn", authn), ("authz", authz)):
            AuthGuardRuntime._apply_secret(
                namespace,
                f"authguard-{role}-secrets",
                {
                    "env": "\n".join(f"{key}={value}" for key, value in payload.items())
                    + "\n"
                },
            )
        print(
            f"  Isolated AuthGuard role credentials ready: {namespace} (values redacted)"
        )
        return AUTH_SECRET, data["AUTHGUARD_LDAP_BIND_PASSWORD"]

    @staticmethod
    def _apply_secret(namespace: str, name: str, data: dict[str, str]) -> None:
        AuthGuardRuntime._apply(
            {
                "apiVersion": "v1",
                "kind": "Secret",
                "metadata": {
                    "name": name,
                    "namespace": namespace,
                    "labels": {"flowgent.io/e2e-owner": config.RESOURCE_PREFIX},
                },
                "type": "Opaque",
                "stringData": data,
            }
        )

    @staticmethod
    def _secret_value(namespace: str, key: str) -> str:
        result = subprocess.run(
            [
                "kubectl",
                "get",
                "secret",
                AUTH_SECRET,
                "-n",
                namespace,
                "-o",
                f"jsonpath={{.data.{key}}}",
            ],
            capture_output=True,
            text=True,
            timeout=20,
        )
        if result.returncode != 0 or not result.stdout:
            raise RuntimeError(f"missing {key} in {namespace}/{AUTH_SECRET}")
        return base64.b64decode(result.stdout).decode()

    @staticmethod
    def _ensure_support(
        authguard_namespace: str, mock_github_namespace: str, bind_password: str
    ) -> None:
        from verifier.infra._ldap import LDAPDeployment
        from verifier.infra._mock_github import MockGitHubDeployment

        if not bind_password:
            bind_password = AuthGuardRuntime._secret_value(
                authguard_namespace, "AUTHGUARD_LDAP_BIND_PASSWORD"
            )
        LDAPDeployment.deploy(
            authguard_namespace, AuthGuardRuntime._ldap_config(bind_password)
        )
        MockGitHubDeployment.deploy(mock_github_namespace)

    @staticmethod
    def _reset_authguard_schema() -> None:
        from verifier.infra._postgres import PgvectorRuntime

        PgvectorRuntime.reset_schema(AUTHGUARD_SCHEMA)

    @staticmethod
    def runtime_config(
        authguard_namespace: str,
        pg_host: str,
        pg_port: str,
        pg_user: str,
        *,
        mock_url: str | None = None,
        ldap_url: str | None = None,
        redis_url: str | None = None,
    ) -> str:
        mock_url = mock_url or (
            f"http://{MOCK_GITHUB_NAME}.{config.MOCK_GITHUB_NAMESPACE}.svc.cluster.local:8080"
        )
        ldap_url = ldap_url or (
            f"ldap://{LDAP_NAME}.{authguard_namespace}.svc.cluster.local:389"
        )
        redis_url = redis_url or (
            f"rediss://{AUTHGUARD_REDIS_NAME}.{authguard_namespace}.svc.cluster.local:6379"
        )
        database = parse.quote(AuthGuardRuntime._postgres_database(), safe="")
        postgres_url = (
            f"postgresql://{pg_host}:{pg_port}/{database}?sslmode=disable"
            f"&options=-csearch_path%3D{AUTHGUARD_SCHEMA}"
        )
        document = {
            "authn": {
                "canonical": {
                    # Explicit GitHub binding is offered on the Account/Security page.
                    "account_linking": {
                        "support_providers": ["oauth2:github"],
                    },
                    "token": {
                        "issuer": AUTHN_ISSUER,
                        "audience": AUDIENCE,
                        "ttl": "30m",
                        "private_key_base64": "${AG_AUTHN_CANONICAL_TOKEN_PRIVATE_KEY_BASE64}",
                    },
                    "challenge_ttl": "2m",
                },
                "resign": {
                    "enabled": True,
                    "max_ttl": "60s",
                    "private_key_base64": "${AG_AUTHN_RESIGN_PRIVATE_KEY_BASE64}",
                },
                "standalone": {
                    "password": {
                        "enabled": True,
                        "min_length": 12,
                        "registration": {
                            "public": {"enabled": False},
                            "invitation": {"enabled": True},
                        },
                        "totp": {
                            "enabled": True,
                            "credential_encryption_key_base64": "${AG_AUTHN_PASSWORD_TOTP_KEY_BASE64}",
                        },
                    },
                    "oidc_server": {
                        "enabled": True,
                        "clients": {
                            "flowgent": {
                                "grant_types": ["authorization_code"],
                                "token_endpoint_auth_method": "none",
                                "redirect_uris": [f"{AUTHN_ISSUER}/auth/oidc/callback"],
                                "scopes": ["openid", "profile", "api"],
                                "browser_session": True,
                            }
                        },
                    },
                    "webauthn": {
                        "enabled": False,
                        "rp_id": "",
                        "rp_origin": "",
                        "rp_name": APPLICATION_DISPLAY_NAME,
                    },
                    "wallet": {"enabled": False},
                },
                "federation": {
                    "ldap": {"enabled": False},
                    "oidc": {"enabled": False},
                    "saml2": {"enabled": False},
                    "oauth2": {
                        "enabled": True,
                        "providers": {
                            "github": {
                                "client_id": GITHUB_CLIENT_ID,
                                "client_secret": "${AG_AUTHN_OAUTH2_GITHUB_SECRET}",
                                "callback_url": f"{AUTHN_ISSUER}/auth/federation/oauth2/github/callback",
                                "authorization": {
                                    "endpoint": f"{mock_url}/github/login/oauth/authorize",
                                    "scopes": ["read:user", "user:email"],
                                },
                                "token": {
                                    "endpoint": f"{mock_url}/github/login/oauth/access_token",
                                    "method": "POST",
                                },
                                "identity": {
                                    "endpoint": f"{mock_url}/github/user",
                                    "subject": "$.id",
                                    "username": "$.login",
                                    "email": "$.email",
                                    "trusted_claims": {"tenant_id": "$.tenant_id"},
                                },
                            }
                        },
                    },
                },
            },
            "server": {
                "authn": {
                    "service_name": "authguard-authn",
                    "api_http_bind": "0.0.0.0:8082",
                },
                "authz": {
                    "service_name": "authguard-authz",
                    "api_http_bind": "0.0.0.0:9090",
                    "ext_auth_grpc_bind": "0.0.0.0:8080",
                    "scope_grpc_bind": "0.0.0.0:8081",
                    "api_key": "${AG_AUTHZ_API_KEY}",
                },
                "tls": {
                    "certificate_base64": "${AG_RUNTIME_TLS_CERTIFICATE_BASE64}",
                    "private_key_base64": "${AG_RUNTIME_TLS_PRIVATE_KEY_BASE64}",
                },
                "shutdown_timeout": "15s",
                "request": {"max_message_bytes": 1048576, "timeout": "5s"},
                "response": {"max_message_bytes": 1048576},
                "performance": {"worker_threads": 2, "max_in_flight_requests": 4096},
            },
            "logging": {"mode": "JSON", "level": "info,tower_http=info"},
            "mgmt": {
                "enabled": True,
                "host": "0.0.0.0",
                "port": 9091,
                "context_path": "/",
                "health": {"liveness_path": "/healthz", "readiness_path": "/readyz"},
                "metrics": {"enabled": True, "path": "/metrics"},
                "otel": {
                    "enabled": False,
                    "endpoint": "http://127.0.0.1:4317",
                    "protocol": "grpc",
                    "timeout": "5s",
                    "sample_rate": 1.0,
                },
            },
            "authz": {
                "identity": {
                    "token_header": "authorization",
                    "principal_id_claim": "principal_id",
                    "principal_kind_claim": "principal_kind",
                    "groups_claim": "authguard_group_ids",
                },
                "scope_delivery": {
                    "direct_urn_limit": 32,
                    "max_direct_header_bytes": 8192,
                    "direct_context_hmac_key": "${AG_AUTHZ_SCOPE_CONTEXT_HMAC_KEY}",
                    "context_ttl": "30s",
                    "scope_token_ttl": "30s",
                },
                "principal_discovery": {
                    "keycloak": {"enabled": False},
                    "ldap": {
                        "enabled": True,
                        "url": ldap_url,
                        "base_dn": "dc=example,dc=org",
                        "auth": {
                            "bind_dn": "cn=svc-authguard,ou=Users,dc=example,dc=org",
                            "bind_password": "${AG_AUTHZ_LDAP_BIND_PASSWORD}",
                        },
                        "user": {
                            "search_base": "",
                            "object_filter": "(objectClass=posixAccount)",
                            "id_attribute": "uidNumber",
                            "name_attribute": "cn",
                            "display_name_attribute": "displayName",
                            "email_attribute": "mail",
                            "search_attributes": [
                                "cn",
                                "displayName",
                                "mail",
                                "uidNumber",
                            ],
                        },
                        "group": {
                            "search_base": "",
                            "object_filter": "(objectClass=posixGroup)",
                            "id_attribute": "gidNumber",
                            "name_attribute": "ou",
                            "display_name_attribute": "ou",
                            "search_attributes": ["ou", "gidNumber"],
                        },
                        "connect_timeout": "3s",
                        "request_timeout": "10s",
                        "max_page_size": 100,
                        "allow_insecure": True,
                    },
                    "custom": {"enabled": False},
                    "scim": {
                        "enabled": False,
                    },
                },
            },
            "storage": {
                "provider": "Postgres",
                "bootstrap_policy": None,
                "sqlite": {
                    "url": "sqlite:///tmp/authguard.db",
                    "max_connections": 1,
                    "connect_timeout": "5s",
                },
                "postgres": {
                    "url": postgres_url,
                    "username": pg_user,
                    "password": "${AUTHGUARD__STORAGE__POSTGRES__PASSWORD}",
                    "max_connections": 10,
                    "min_connections": 0,
                    "connect_timeout": "5s",
                    "idle_timeout": "10m",
                    "validate_on_acquire": True,
                },
            },
            "cache": {
                "provider": "Redis",
                "memory": {
                    "initial_capacity": 32,
                    "max_capacity": 65535,
                    "ttl": "1h",
                    "eviction_policy": "LRU",
                },
                "redis": {
                    "nodes": [redis_url],
                    "username": "default",
                    "password": "${AUTHGUARD__CACHE__REDIS__PASSWORD}",
                    "key_prefix": f"{config.RESOURCE_PREFIX}:authguard",
                    "connection_timeout": "3s",
                    "response_timeout": "6s",
                    "retries": 8,
                    "max_retry_wait": "15s",
                    "min_retry_wait": "500ms",
                    "read_from_replica": False,
                },
            },
        }
        return yaml.safe_dump(document, sort_keys=False)

    @staticmethod
    def application_registration() -> dict:
        hosts = list(dict.fromkeys((APPLICATION_HOST, BROWSER_HOST)))
        return {
            "hosts": hosts,
            "display_name": APPLICATION_DISPLAY_NAME,
            "logo": "/auth/assets/themes/custom/flowgent.svg",
            "theme": {
                "id": "flowgent",
                "stylesheet": "/auth/assets/themes/custom/flowgent.css",
            },
            "return_uris": [f"https://{host}/**" for host in hosts],
        }

    @staticmethod
    def prepare(
        namespace: str,
        pg_host: str,
        pg_port: str,
        pg_user: str,
        pg_password: str,
    ) -> dict:
        print("\n-- Preparing isolated AuthGuard identity services --")
        AuthGuardRuntime._ensure_namespace(namespace, "authguard")
        AuthGuardRuntime._ensure_namespace(config.MOCK_GITHUB_NAMESPACE, "mock-github")
        issuer = CertificateRuntime.install(namespace)
        if not KubernetesImageManager.import_authguard():
            raise RuntimeError("isolated AuthGuard image is unavailable")
        if not KubernetesImageManager.import_authguard_web():
            raise RuntimeError("isolated AuthGuard Web image is unavailable")
        secret_name, bind_password = AuthGuardRuntime._ensure_secret(namespace)
        AuthGuardRuntime._ensure_acceptance_credentials(namespace)
        AuthGuardRuntime._reset_authguard_schema()
        AuthGuardRuntime._ensure_support(
            namespace, config.MOCK_GITHUB_NAMESPACE, bind_password
        )
        jwks = AuthGuardRuntime._secret_value(namespace, "AUTHGUARD_AUTHN_SESSION_JWKS")
        return {
            "application": {"enabled": False},
            "postgresql": {"enabled": False},
            "emqx": {"enabled": False},
            "redis": {"enabled": False},
            "jaeger": {"enabled": False},
            "prometheus": {"enabled": False},
            "global": {
                "pki": {"issuerRef": issuer},
                "authguard": {
                    "themeConfigMap": "authguard-theme-v1",
                    "themeRevision": "1",
                },
            },
            "authguard-middleware": {
                "enabled": True,
                "adapter": {
                    "enabled": True,
                    "existingSecret": secret_name,
                    "hmacKey": "AUTHGUARD_ACCESS_CONTEXT_HMAC_KEY",
                },
                "fullnameOverride": AUTHGUARD_NAME,
                "secrets": {
                    "provider": "kubernetes",
                    "kubernetes": {
                        "authnSecretName": "authguard-authn-secrets",
                        "authzSecretName": "authguard-authz-secrets",
                    },
                },
                "redis_cluster": {
                    "enabled": True,
                    "fullnameOverride": AUTHGUARD_REDIS_NAME,
                    "existingSecret": secret_name,
                    "existingSecretPasswordKey": "AUTHGUARD__CACHE__REDIS__PASSWORD",
                    "cluster": {"nodes": 3, "replicas": 0},
                    "redis": {
                        "resources": {
                            "requests": {"cpu": "10m", "memory": "48Mi"},
                            "limits": {"cpu": "250m", "memory": "192Mi"},
                        }
                    },
                },
                "postgresql": {"enabled": False},
                "jaeger": {"enabled": False},
                "envoy_gateway": {
                    "enabled": True,
                    "nameOverride": ENVOY_GATEWAY_NAME,
                    "fullnameOverride": ENVOY_GATEWAY_NAME,
                    "deployment": {"replicas": 1},
                    "config": {
                        "envoyGateway": {
                            "gateway": {"controllerName": GATEWAY_CONTROLLER}
                        }
                    },
                    "ext_authz": {
                        "enabled": True,
                        "gateway": {
                            "create": True,
                            "name": GATEWAY_NAME,
                            "httpPort": GATEWAY_HTTP_PORT,
                            "tls": {"port": GATEWAY_LISTENER_PORT},
                            "certs": {"ipAddresses": ["127.0.0.1", "::1"]},
                            "className": GATEWAY_CLASS,
                            "controllerName": GATEWAY_CONTROLLER,
                            "envoyDeploymentName": ENVOY_DATA_PLANE_NAME,
                        },
                        "authguardRoute": {
                            # Flowgent owns its cross-namespace API route. Keeping
                            # the backend local to the business namespace avoids
                            # an unnecessary ReferenceGrant for Service access.
                            "enabled": False,
                            "name": f"{config.RESOURCE_PREFIX}-api",
                            "hostnames": [APPLICATION_HOST, BROWSER_HOST],
                            "path": "/api/",
                            "backend": {
                                "name": f"{config.RELEASE_NAME}-apiserver",
                                "port": 9999,
                            },
                        },
                        "authnRoute": {
                            "enabled": True,
                            "name": "authguard-authn",
                            "hostnames": [APPLICATION_HOST, BROWSER_HOST],
                        },
                        "protectedRouteSelector": {
                            "matchLabels": {"authguard.io/protected": "true"},
                            "namespaces": {"from": "All"},
                        },
                    },
                },
                "authguard": {
                    "applications": {
                        "flowgent": AuthGuardRuntime.application_registration()
                    },
                    "authn": {
                        "enabled": True,
                        "replicaCount": 1,
                        "image": {
                            "repository": AUTHGUARD_IMAGE.rsplit(":", 1)[0],
                            "tag": AUTHGUARD_IMAGE.rsplit(":", 1)[1],
                            "pullPolicy": "Never",
                        },
                        "canonical_jwt": {
                            "issuer": AUTHN_ISSUER,
                            "audiences": [AUDIENCE],
                            "local_jwks": {"inline": jwks, "existing_config_map": ""},
                            "remote_jwks": {"uri": "", "backend_refs": []},
                        },
                        "disruptionBudget": {"enabled": False},
                    },
                    "web": {
                        "enabled": True,
                        "replicaCount": 1,
                        "image": {
                            "repository": AUTHGUARD_WEB_IMAGE.rsplit(":", 1)[0],
                            "tag": AUTHGUARD_WEB_IMAGE.rsplit(":", 1)[1],
                            "pullPolicy": "Never",
                        },
                        "route": {
                            "enabled": True,
                            "hostnames": [APPLICATION_HOST, BROWSER_HOST],
                            "dashboard": {"enabled": False, "hostnames": []},
                        },
                    },
                    "authz": {
                        "replicaCount": 1,
                        "image": {
                            "repository": AUTHGUARD_IMAGE.rsplit(":", 1)[0],
                            "tag": AUTHGUARD_IMAGE.rsplit(":", 1)[1],
                            "pullPolicy": "Never",
                        },
                        "disruptionBudget": {"enabled": False},
                        "networkPolicy": {"enabled": False},
                    },
                    "authguard-config": AuthGuardRuntime.runtime_config(
                        namespace, pg_host, pg_port, pg_user
                    ),
                },
            },
        }

    @staticmethod
    def sync_adapter_secret(source_namespace: str, target_namespace: str) -> str:
        AuthGuardRuntime._ensure_namespace(target_namespace, "flowgent")
        hmac_key = AuthGuardRuntime._secret_value(
            source_namespace, "AUTHGUARD_ACCESS_CONTEXT_HMAC_KEY"
        )
        AuthGuardRuntime._apply(
            {
                "apiVersion": "v1",
                "kind": "Secret",
                "metadata": {
                    "name": ADAPTER_SECRET,
                    "namespace": target_namespace,
                    "labels": {"flowgent.io/e2e-owner": config.RESOURCE_PREFIX},
                },
                "type": "Opaque",
                "stringData": {
                    "AUTHGUARD_ACCESS_CONTEXT_HMAC_KEY": hmac_key,
                    "AUTHGUARD_TOKEN_PUBLIC_KEY_BASE64": AuthGuardRuntime._secret_value(
                        source_namespace, "AUTHGUARD_TOKEN_PUBLIC_KEY_BASE64"
                    ),
                },
            }
        )
        return ADAPTER_SECRET

    @staticmethod
    def _reconcile_gateway_class(release: str, namespace: str) -> None:
        """Remove only a stale, unreferenced class owned by this E2E lineage."""
        current = subprocess.run(
            ["kubectl", "get", "gatewayclass", GATEWAY_CLASS, "-o", "json"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if current.returncode != 0:
            return

        gateway_class = json.loads(current.stdout)
        metadata = gateway_class.get("metadata", {})
        annotations = metadata.get("annotations", {})
        owner = (
            annotations.get("meta.helm.sh/release-name"),
            annotations.get("meta.helm.sh/release-namespace"),
        )
        desired_owner = (release, namespace)
        deleting = bool(metadata.get("deletionTimestamp"))
        if owner == desired_owner and not deleting:
            return

        gateways_result = subprocess.run(
            [
                "kubectl",
                "get",
                "gateways.gateway.networking.k8s.io",
                "-A",
                "-o",
                "json",
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if gateways_result.returncode != 0:
            raise RuntimeError(
                f"cannot inspect Gateways before reconciling GatewayClass {GATEWAY_CLASS}: "
                f"{gateways_result.stderr.strip()[-300:]}"
            )
        gateways = json.loads(gateways_result.stdout).get("items", [])
        references = [
            f"{item.get('metadata', {}).get('namespace', '')}/"
            f"{item.get('metadata', {}).get('name', '')}"
            for item in gateways
            if item.get("spec", {}).get("gatewayClassName") == GATEWAY_CLASS
        ]
        if references:
            raise RuntimeError(
                f"refusing to replace GatewayClass {GATEWAY_CLASS}; still referenced by "
                f"{', '.join(sorted(references))}"
            )

        if deleting:
            command = [
                "kubectl",
                "patch",
                "gatewayclass",
                GATEWAY_CLASS,
                "--type=merge",
                "-p",
                '{"metadata":{"finalizers":[]}}',
            ]
        else:
            command = [
                "kubectl",
                "delete",
                "gatewayclass",
                GATEWAY_CLASS,
                "--wait=true",
                "--timeout=60s",
            ]
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=90,
        )
        if result.returncode != 0:
            detail = (result.stdout + result.stderr).strip()[-500:]
            raise RuntimeError(
                f"stale GatewayClass {GATEWAY_CLASS} reconciliation failed: {detail}"
            )
        print(
            f"  Reconciled stale GatewayClass {GATEWAY_CLASS} "
            f"(previous owner={owner[1]}/{owner[0]})"
        )

    @staticmethod
    def install_or_upgrade(release: str, namespace: str, values: dict) -> None:
        AuthGuardRuntime._reconcile_gateway_class(release, namespace)
        CertificateRuntime.prepare(release, namespace, values)
        chart = str(config.HELM_CHART)
        with E2EProcessHelper.private_file(json.dumps(values)) as values_file:
            result = subprocess.run(
                [
                    "helm",
                    "upgrade",
                    "--install",
                    release,
                    chart,
                    "-n",
                    namespace,
                    "--create-namespace",
                    "--timeout",
                    "600s",
                    "--wait",
                    "--post-renderer",
                    str(
                        config.USE_CASE_DIR / "verifier/infra/_gateway_post_renderer.py"
                    ),
                    "-f",
                    str(values_file),
                ],
                capture_output=True,
                text=True,
                timeout=660,
            )
        if result.returncode != 0:
            detail = (result.stdout + result.stderr).strip()[-1200:]
            raise RuntimeError(f"AuthGuard Helm upgrade failed: {detail}")
        # The AuthGuard schema is reset immediately before this upgrade. An
        # unchanged Helm template would otherwise retain processes connected to
        # the newly empty schema and skip startup migrations entirely. Redis is
        # deliberately retained: rolling its emptyDir-backed cluster members
        # would destroy their cluster configuration.
        resources = (
            f"deployment/{AUTHGUARD_NAME}",
            f"deployment/{AUTHGUARD_NAME}-authn",
        )
        for resource in resources:
            restart = subprocess.run(
                ["kubectl", "rollout", "restart", resource, "-n", namespace],
                capture_output=True,
                text=True,
                timeout=60,
            )
            if restart.returncode != 0:
                detail = (restart.stdout + restart.stderr).strip()[-500:]
                raise RuntimeError(f"AuthGuard restart failed for {resource}: {detail}")
            ready = subprocess.run(
                [
                    "kubectl",
                    "rollout",
                    "status",
                    resource,
                    "-n",
                    namespace,
                    "--timeout=300s",
                ],
                capture_output=True,
                text=True,
                timeout=330,
            )
            if ready.returncode != 0:
                detail = (ready.stdout + ready.stderr).strip()[-500:]
                raise RuntimeError(
                    f"AuthGuard restart timed out for {resource}: {detail}"
                )
        CertificateRuntime.pin_gateway(namespace)
        print(f"  AuthGuard release ready: {namespace}/{release}")

    @staticmethod
    def _forward(namespace: str, service: str, remote_port: int):
        return E2EKubernetesDeployer.port_forward(
            namespace, f"service/{service}", remote_port
        )

    @staticmethod
    def _api(
        port: int,
        path: str,
        token: str,
        method: str = "GET",
        payload: dict | None = None,
        headers: dict | None = None,
        *,
        tls: bool = True,
    ):
        def response_body(response) -> dict:
            raw = response.read()
            if not raw:
                return {}
            try:
                return json.loads(raw)
            except json.JSONDecodeError:
                return {"raw": raw.decode(errors="replace")}

        body = None if payload is None else json.dumps(payload).encode()
        request_headers = {"Content-Type": "application/json", **(headers or {})}
        if token:
            request_headers["Authorization"] = f"Bearer {token}"
        req = request.Request(
            f"{'https' if tls else 'http'}://127.0.0.1:{port}{path}",
            data=body,
            method=method,
            headers=request_headers,
        )
        try:
            with request.urlopen(
                req,
                timeout=20,
                **({"context": CertificateRuntime.context()} if tls else {}),
            ) as response:
                return response.status, response.headers, response_body(response)
        except error.HTTPError as response:
            return response.code, response.headers, response_body(response)

    @staticmethod
    def _browser_login(
        authn_port: int,
        *,
        mock_port: int | None = None,
        credentials: tuple[str, str] | None = None,
        invitation: dict | None = None,
        account_namespace: str | None = None,
    ) -> tuple[str, str]:
        """Complete the real AS ceremony and S256 code exchange over a private tunnel."""
        opener = request.build_opener(
            request.HTTPSHandler(context=CertificateRuntime.context()),
            type(
                "NoRedirect",
                (request.HTTPRedirectHandler,),
                {"redirect_request": lambda *_: None},
            )(),
        )
        cookies = SimpleCookie()

        def send(path: str, *, payload: dict | None = None, form: dict | None = None):
            body = json.dumps(payload).encode() if payload is not None else None
            content_type = "application/json"
            if form is not None:
                body = parse.urlencode(form).encode()
                content_type = "application/x-www-form-urlencoded"
            headers = {
                "Host": parse.urlsplit(AUTHN_ISSUER).netloc,
                "Content-Type": content_type,
                "Cookie": "; ".join(
                    f"{key}={value.value}" for key, value in cookies.items()
                ),
            }
            req = request.Request(
                f"https://127.0.0.1:{authn_port}{path}", data=body, headers=headers
            )
            try:
                response = opener.open(req, timeout=20)
            except error.HTTPError as failure:
                response = failure
            with response:
                for value in response.headers.get_all("Set-Cookie", []):
                    cookies.load(value)
                raw = response.read()
                document = (
                    json.loads(raw)
                    if raw and response.headers.get_content_type() == "application/json"
                    else {}
                )
                return response.status, response.headers, document

        if credentials is not None:
            if account_namespace is None:
                raise RuntimeError("Password account requires its isolated namespace")
            username, password = credentials
            if invitation is None:
                account = AuthGuardRuntime._existing_secret_data(
                    account_namespace, ACCEPTANCE_SECRET
                )
                counter, proof = next_totp(
                    account["totp-secret"], int(account.get("totp-counter", "0"))
                )
                status, _, ceremony = send(
                    "/auth/password/verify",
                    payload={"login": username, "password": password, "totp": proof},
                )
                if status != 200:
                    raise RuntimeError(f"Password AS login failed: HTTP {status}")
                AuthGuardRuntime._apply_secret(
                    account_namespace, ACCEPTANCE_SECRET, {"totp-counter": str(counter)}
                )
            else:
                code = parse.parse_qs(
                    parse.urlsplit(invitation["invitation_url"]).fragment
                )["code"][0]
                status, _, ceremony = send(
                    "/auth/password/activation/challenge",
                    payload={
                        "code": code,
                        "password": password,
                        "displayName": ACCEPTANCE_DISPLAY_NAME,
                    },
                )
                if (
                    status != 200
                    or not ceremony.get("secret")
                    or ceremony.get("existingTotp")
                ):
                    raise RuntimeError(
                        f"Account activation challenge failed: HTTP {status}"
                    )
                # Use the preceding valid counter so the browser can prove the next one.
                counter = int(time.time()) // 30 - 1
                status, _, activated = send(
                    "/auth/password/activation/verify",
                    payload={
                        "challengeId": ceremony["challengeId"],
                        "totp": totp(ceremony["secret"], counter),
                    },
                )
                if (
                    status != 200
                    or "accessToken" in activated
                    or "access_token" in activated
                ):
                    raise RuntimeError(f"Account activation failed: HTTP {status}")
                AuthGuardRuntime._apply_secret(
                    account_namespace,
                    ACCEPTANCE_SECRET,
                    {"totp-secret": ceremony["secret"], "totp-counter": str(counter)},
                )
        else:
            status, _, connection = send("/auth/federation/oauth2/github/connect")
            if status != 200 or mock_port is None:
                raise RuntimeError(f"GitHub federation connect failed: HTTP {status}")
            provider = parse.urlsplit(connection["authorizationUri"])
            try:
                opener.open(
                    f"http://127.0.0.1:{mock_port}{provider.path}?{provider.query}",
                    timeout=20,
                )
                raise RuntimeError("GitHub provider did not return a callback")
            except error.HTTPError as response:
                if response.code not in (302, 303):
                    raise
                callback = parse.urlsplit(response.headers["Location"])
            status, _, _ = send(callback.path + "?" + callback.query)
            if status not in (200, 303):
                raise RuntimeError(f"GitHub AS callback failed: HTTP {status}")

        verifier = secrets.token_urlsafe(48)
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .decode()
            .rstrip("=")
        )
        state, nonce = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
        redirect = f"{AUTHN_ISSUER}/auth/oidc/callback"
        status, headers, _ = send(
            "/auth/oidc/authorize?"
            + parse.urlencode(
                {
                    "client_id": "flowgent",
                    "redirect_uri": redirect,
                    "response_type": "code",
                    "scope": "openid profile api",
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "state": state,
                    "nonce": nonce,
                }
            )
        )
        result = parse.parse_qs(parse.urlsplit(headers.get("Location", "")).query)
        if status != 303 or result.get("state") != [state] or "code" not in result:
            raise RuntimeError(
                f"OIDC authorization did not issue a bound code: HTTP {status}"
            )
        status, _, tokens = send(
            "/auth/oidc/token",
            form={
                "grant_type": "authorization_code",
                "client_id": "flowgent",
                "redirect_uri": redirect,
                "code": result["code"][0],
                "code_verifier": verifier,
            },
        )
        if status != 200 or not tokens.get("access_token"):
            raise RuntimeError(f"OIDC token exchange failed: HTTP {status}")
        status, _, session = send("/auth/session")
        principal = session.get("principal", {})
        if status != 200 or not principal.get("principalId"):
            raise RuntimeError(f"OIDC browser session failed: HTTP {status}")
        if uuid.UUID(principal["principalId"]).version != 7:
            raise RuntimeError("AuthN did not generate a UUIDv7 Principal")
        return tokens["access_token"], principal["principalId"]

    @staticmethod
    def _social_login(namespace: str, mock_github_namespace: str) -> tuple[str, str]:
        with (
            AuthGuardRuntime._forward(
                namespace, f"{AUTHGUARD_NAME}-authn", 8082
            ) as authn_port,
            AuthGuardRuntime._forward(
                mock_github_namespace, MOCK_GITHUB_NAME, 8080
            ) as mock_port,
        ):
            return AuthGuardRuntime._browser_login(authn_port, mock_port=mock_port)

    @staticmethod
    def _standalone_login(namespace: str) -> tuple[str, str]:
        credentials = AuthGuardRuntime._ensure_acceptance_credentials(namespace)
        account = AuthGuardRuntime._existing_secret_data(namespace, ACCEPTANCE_SECRET)
        if account.get("totp-secret"):
            with AuthGuardRuntime._forward(
                namespace, f"{AUTHGUARD_NAME}-authn", 8082
            ) as port:
                try:
                    return AuthGuardRuntime._browser_login(
                        port, credentials=credentials, account_namespace=namespace
                    )
                except RuntimeError as failure:
                    if str(failure) != "Password AS login failed: HTTP 401":
                        raise
        api_key = AuthGuardRuntime._secret_value(
            namespace, "AUTHGUARD__AUTHZ__API__TOKEN"
        )
        with AuthGuardRuntime._forward(namespace, AUTHGUARD_NAME, 9090) as admin_port:
            status, _, invitation = AuthGuardRuntime._api(
                admin_port,
                "/api/v1/principal-invitations",
                api_key,
                method="POST",
                payload={
                    "email": credentials[0],
                    "display_name": ACCEPTANCE_DISPLAY_NAME,
                },
            )
            if status != 201:
                raise RuntimeError(f"Acceptance invitation failed: HTTP {status}")
        with AuthGuardRuntime._forward(
            namespace, f"{AUTHGUARD_NAME}-authn", 8082
        ) as port:
            return AuthGuardRuntime._browser_login(
                port,
                credentials=credentials,
                invitation=invitation,
                account_namespace=namespace,
            )

    @staticmethod
    def _install_policy(
        port: int,
        api_token: str,
        principal_id: str,
        acceptance_principal_id: str | None = None,
    ) -> None:
        groups = {}
        for name in (
            "global-platform-security",
            "security-automation-owners",
            "emea-appsec",
            "global-model-risk",
            "global-regulatory-audit",
        ):
            status, _, result = AuthGuardRuntime._api(
                port,
                "/api/v1/principal-discovery/search",
                api_token,
                "POST",
                {
                    "text": name,
                    "kinds": ["GROUP"],
                    "provider_ids": ["ldap"],
                    "per_provider_limit": 20,
                    "cursors": {},
                },
            )
            candidates = result.get("principals", [])
            if status != 200 or len(candidates) != 1:
                raise RuntimeError(f"LDAP discovery failed for {name}: HTTP {status}")
            status, _, principal = AuthGuardRuntime._api(
                port,
                "/api/v1/principal-discovery/materialize",
                api_token,
                "POST",
                {"reference": candidates[0]["reference"]},
            )
            if status != 201 or uuid.UUID(principal["id"]).version != 7:
                raise RuntimeError(
                    f"LDAP materialization failed for {name}: HTTP {status}"
                )
            groups[name] = principal["id"]
        status, _, current = AuthGuardRuntime._api(port, "/api/v1/policy", api_token)
        if status != 200:
            raise RuntimeError(f"Read AuthGuard policy failed: HTTP {status}")
        revision = int(current["revision"])
        status, _, updated = AuthGuardRuntime._api(
            port,
            "/api/v1/policy",
            api_token,
            "PUT",
            AuthGuardRuntime._policy(
                revision, principal_id, acceptance_principal_id, group_principals=groups
            ),
            {"If-Match": str(revision)},
        )
        if status != 200 or int(updated.get("revision", 0)) <= revision:
            raise RuntimeError(f"Replace AuthGuard policy failed: HTTP {status}")

    @staticmethod
    def _policy(
        revision: int,
        github_principal_id: str,
        acceptance_principal_id: str | None = None,
        *,
        group_principals: dict[str, str],
    ) -> dict:
        methods = {
            "flowgent.api.read": ["GET"],
            "flowgent.api.operate": ["POST", "PUT", "PATCH"],
            "flowgent.api.delete": ["DELETE"],
        }
        actions = []
        for action, action_methods in methods.items():
            matchers = []
            for depth in range(1, 7):
                suffix = "/".join(
                    f"{{segment_{index}}}" for index in range(1, depth + 1)
                )
                urn_suffix = "/".join(
                    f"{{segment_{index}}}" for index in range(1, depth + 1)
                )
                matchers.append(
                    {
                        "id": f"019c3a51-0000-7000-8000-{(list(methods).index(action) + 1) * 100 + depth:012x}",
                        "methods": action_methods,
                        "hosts": [],
                        "path": f"/api/v1/{{namespace}}/{suffix}",
                        "resource_urn": f"urn:iam:prod:global:flowgent:example-corp:namespace/{{namespace}}/{urn_suffix}",
                        "parent_urns": [],
                    }
                )
            actions.append(
                {
                    "identifier": action,
                    "description": action,
                    "route_matchers": matchers,
                }
            )
        roles = [
            {
                "id": "019c3a51-0000-7000-8000-000000000001",
                "name": "Global Platform Security Administrator",
                "description": "Break-glass governed administration of Flowgent security automation",
                "action_ids": list(methods),
            },
            {
                "id": "019c3a51-0000-7000-8000-000000000002",
                "name": "Security Automation Owner",
                "description": "Own, operate, and retire security autonomy workflows",
                "action_ids": list(methods),
            },
            {
                "id": "019c3a51-0000-7000-8000-000000000003",
                "name": "Application Security Analyst",
                "description": "Investigate findings and operate remediation graphs without destructive administration",
                "action_ids": ["flowgent.api.read", "flowgent.api.operate"],
            },
            {
                "id": "019c3a51-0000-7000-8000-000000000004",
                "name": "Independent Model Risk Approver",
                "description": "Review evidence and resolve human approval gates",
                "action_ids": ["flowgent.api.read", "flowgent.api.operate"],
            },
            {
                "id": "019c3a51-0000-7000-8000-000000000005",
                "name": "Regulatory Auditor",
                "description": "Read-only access to runs, traces, approvals, and immutable evidence",
                "action_ids": ["flowgent.api.read"],
            },
        ]
        tenant_scope = "urn:iam:prod:global:flowgent:example-corp:namespace/**"
        bindings = [
            {
                "id": "019c3a51-0000-7000-8000-000000000006",
                "principal_id": github_principal_id,
                "role_id": "019c3a51-0000-7000-8000-000000000001",
                "effect": "ALLOW",
                "resource_urn": f"urn:iam:prod:global:flowgent:example-corp:namespace/{config.NAMESPACE_ID}/**",
                "conditions": {},
            },
            {
                "id": "019c3a51-0000-7000-8000-000000000007",
                "principal_id": github_principal_id,
                "role_id": "019c3a51-0000-7000-8000-000000000001",
                "effect": "DENY",
                "resource_urn": f"urn:iam:prod:global:flowgent:example-corp:namespace/{config.NAMESPACE_ID}/agent-graphs/security-autonomy-fixer/**",
                "conditions": {},
            },
            {
                "id": "019c3a51-0000-7000-8000-000000000008",
                "principal_id": group_principals["global-platform-security"],
                "role_id": "019c3a51-0000-7000-8000-000000000001",
                "effect": "ALLOW",
                "resource_urn": tenant_scope,
                "conditions": {},
            },
            {
                "id": "019c3a51-0000-7000-8000-000000000009",
                "principal_id": group_principals["security-automation-owners"],
                "role_id": "019c3a51-0000-7000-8000-000000000002",
                "effect": "ALLOW",
                "resource_urn": f"urn:iam:prod:global:flowgent:example-corp:namespace/{config.NAMESPACE_ID}/**",
                "conditions": {},
            },
            {
                "id": "019c3a51-0000-7000-8000-00000000000a",
                "principal_id": group_principals["emea-appsec"],
                "role_id": "019c3a51-0000-7000-8000-000000000003",
                "effect": "ALLOW",
                "resource_urn": f"urn:iam:prod:global:flowgent:example-corp:namespace/{config.NAMESPACE_ID}/**",
                "conditions": {},
            },
            {
                "id": "019c3a51-0000-7000-8000-00000000000b",
                "principal_id": group_principals["global-model-risk"],
                "role_id": "019c3a51-0000-7000-8000-000000000004",
                "effect": "ALLOW",
                "resource_urn": tenant_scope,
                "conditions": {"subject": {"mfa": True}},
            },
            {
                "id": "019c3a51-0000-7000-8000-00000000000c",
                "principal_id": group_principals["global-regulatory-audit"],
                "role_id": "019c3a51-0000-7000-8000-000000000005",
                "effect": "ALLOW",
                "resource_urn": tenant_scope,
                "conditions": {},
            },
        ]
        if acceptance_principal_id:
            bindings.append(
                {
                    "id": "019c3a51-0000-7000-8000-00000000000d",
                    "principal_id": acceptance_principal_id,
                    "role_id": "019c3a51-0000-7000-8000-000000000001",
                    "effect": "ALLOW",
                    "resource_urn": (
                        "urn:iam:prod:global:flowgent:example-corp:namespace/"
                        f"{config.NAMESPACE_ID}/**"
                    ),
                    "conditions": {},
                }
            )
        return {
            "revision": revision,
            "actions": actions,
            "roles": roles,
            "role_bindings": bindings,
        }

    @staticmethod
    def _wait_authguard_ready(namespace: str) -> None:
        resources = (
            f"statefulset/{AUTHGUARD_REDIS_NAME}",
            f"deployment/{AUTHGUARD_NAME}",
            f"deployment/{AUTHGUARD_NAME}-authn",
            f"deployment/{AUTHGUARD_NAME}-web",
            f"deployment/{ENVOY_GATEWAY_NAME}",
        )
        for resource in resources:
            result = subprocess.run(
                [
                    "kubectl",
                    "rollout",
                    "status",
                    resource,
                    "-n",
                    namespace,
                    "--timeout=300s",
                ],
                capture_output=True,
                text=True,
                timeout=330,
            )
            if result.returncode != 0:
                detail = (result.stdout + result.stderr).strip()[-600:]
                raise RuntimeError(
                    f"AuthGuard resource not ready: {resource}: {detail}"
                )
        deadline = time.time() + 300
        while time.time() < deadline:
            result = subprocess.run(
                [
                    "kubectl",
                    "get",
                    "gateway",
                    GATEWAY_NAME,
                    "-n",
                    namespace,
                    "-o",
                    "json",
                ],
                capture_output=True,
                text=True,
                timeout=20,
            )
            if result.returncode == 0:
                gateway = json.loads(result.stdout)
                listener_conditions = [
                    condition
                    for listener in gateway.get("status", {}).get("listeners", [])
                    for condition in listener.get("conditions", [])
                ]
                if any(
                    condition.get("type") == "Programmed"
                    and condition.get("status") == "True"
                    for condition in listener_conditions
                ):
                    return
            time.sleep(3)
        raise RuntimeError("AuthGuard Gateway listener was not programmed within 300s")

    @staticmethod
    def bootstrap_and_verify(
        namespace: str,
        *,
        flowgent_namespace: str,
        mock_github_namespace: str,
        verify_resource_scope: bool = True,
    ) -> None:
        print(
            "\n-- Verifying LDAP federation, GitHub AuthN, and Envoy/AuthGuard authorization --"
        )
        AuthGuardRuntime._wait_authguard_ready(namespace)
        token, github_principal_id = AuthGuardRuntime._social_login(
            namespace, mock_github_namespace
        )
        acceptance_token, acceptance_principal_id = AuthGuardRuntime._standalone_login(
            namespace
        )
        api_token = AuthGuardRuntime._secret_value(
            namespace, "AUTHGUARD__AUTHZ__API__TOKEN"
        )
        authz_service = AUTHGUARD_NAME
        with AuthGuardRuntime._forward(namespace, authz_service, 9090) as port:
            AuthGuardRuntime._install_policy(
                port, api_token, github_principal_id, acceptance_principal_id
            )

        if verify_resource_scope:
            # Config import intentionally follows Helm deployment in runner.py.
            # Only the post-import scenario may assert against this fixture; the
            # deployment bootstrap still proves the identity and edge contracts.
            with AuthGuardRuntime._forward(
                flowgent_namespace, f"{config.RELEASE_NAME}-apiserver", 9990
            ) as internal_api_port:
                status, _, _ = AuthGuardRuntime._api(
                    internal_api_port,
                    f"/api/v1/{config.NAMESPACE_ID}/agent-graphs/security-autonomy-fixer",
                    "",
                    tls=False,
                )
                if status != 200:
                    raise RuntimeError(
                        "resource-level AuthGuard fixture is absent from the trusted internal API: "
                        f"HTTP {status}"
                    )

        # Prove the canonical GitHub JWT traverses Envoy, is authorized by the
        # imported policy, and reaches Flowgent with a valid signed access context.
        rc, service = E2EProcessHelper.legacy(
            [
                "kubectl",
                "get",
                "service",
                "-n",
                namespace,
                "-l",
                f"gateway.envoyproxy.io/owning-gateway-name={GATEWAY_NAME}",
                "-o",
                "jsonpath={.items[0].metadata.name}",
            ],
            timeout=20,
        )
        if rc != 0 or not service.strip():
            raise RuntimeError("Envoy data-plane Service was not created")
        with AuthGuardRuntime._forward(
            namespace, service.strip(), GATEWAY_LISTENER_PORT
        ) as gateway_port:
            if verify_resource_scope:
                CertificateRuntime.verify_gateway(
                    namespace,
                    service.strip(),
                    APPLICATION_HOST,
                    GATEWAY_LISTENER_PORT,
                    GATEWAY_HTTP_PORT,
                )
            status, _, metadata = AuthGuardRuntime._api(
                gateway_port,
                "/.well-known/authn.json",
                "",
                headers={"Host": APPLICATION_HOST},
            )
            application = metadata.get("bizApp", {})
            if status != 200 or application.get("id") != "flowgent":
                raise RuntimeError(
                    f"AuthN Application metadata failed: HTTP {status} application={application}"
                )
            standalone = metadata.get("standalone", {})
            if not standalone.get("password", {}).get("enabled") or not standalone.get(
                "password", {}
            ).get("totp", {}).get("enabled"):
                raise RuntimeError(
                    "acceptance login metadata must enable password and TOTP: "
                    f"{standalone}"
                )
            status, _, _ = AuthGuardRuntime._api(
                gateway_port,
                "/auth/login",
                "",
                headers={"Host": APPLICATION_HOST},
            )
            if status != 200:
                raise RuntimeError(f"Hosted Login route failed: HTTP {status}")
            status, _, graph_page = AuthGuardRuntime._api(
                gateway_port,
                f"/api/v1/{config.NAMESPACE_ID}/agent-graphs",
                token,
                headers={"Host": APPLICATION_HOST},
            )
            if status != 200:
                raise RuntimeError(
                    f"GitHub -> Envoy -> AuthGuard -> Flowgent request failed: HTTP {status}"
                )
            status, _, _ = AuthGuardRuntime._api(
                gateway_port,
                f"/api/v1/{config.NAMESPACE_ID}/agent-graphs",
                "",
                headers={"Host": APPLICATION_HOST},
            )
            if status not in (401, 403):
                raise RuntimeError(
                    f"anonymous Gateway API request did not fail closed: HTTP {status}"
                )
            if verify_resource_scope:
                graph_items = (
                    graph_page
                    if isinstance(graph_page, list)
                    else graph_page.get("items", [])
                )
                visible_agent_graph_ids = {
                    item.get("agent_graph_id")
                    for item in graph_items
                    if isinstance(item, dict)
                }
                if "security-autonomy-fixer" in visible_agent_graph_ids:
                    raise RuntimeError(
                        "AuthGuard row-level DENY was not appended to the AgentGraph repository query"
                    )
                status, _, _ = AuthGuardRuntime._api(
                    gateway_port,
                    f"/api/v1/{config.NAMESPACE_ID}/agent-graphs/security-autonomy-fixer",
                    token,
                    headers={"Host": APPLICATION_HOST},
                )
                if status != 403:
                    raise RuntimeError(
                        "AuthGuard exact-resource DENY did not fail closed: "
                        f"HTTP {status}"
                    )
                status, _, _ = AuthGuardRuntime._api(
                    gateway_port,
                    f"/api/v1/{config.NAMESPACE_ID}/agent-graphs/security-autonomy-fixer",
                    acceptance_token,
                    headers={"Host": APPLICATION_HOST},
                )
                if status != 200:
                    raise RuntimeError(
                        "standalone acceptance administrator could not access the retained "
                        f"fixture through Envoy/AuthGuard: HTTP {status}"
                    )
            status, _, _ = AuthGuardRuntime._api(
                gateway_port,
                f"/api/v1/{config.RESOURCE_PREFIX}-forbidden/agent-graphs",
                token,
                headers={"Host": APPLICATION_HOST},
            )
            if status not in (401, 403):
                raise RuntimeError(
                    "namespace resource outside the AuthGuard grant did not fail closed: "
                    f"HTTP {status}"
                )
            status, _, _ = AuthGuardRuntime._api(
                gateway_port,
                f"/api/v1/{config.NAMESPACE_ID}/agent-graphs",
                "invalid",
                headers={"Host": APPLICATION_HOST},
            )
            if status not in (401, 403):
                raise RuntimeError(f"invalid JWT did not fail closed: HTTP {status}")
        with AuthGuardRuntime._forward(
            flowgent_namespace, f"{config.RELEASE_NAME}-apiserver", 9999
        ) as external_api_port:
            status, _, _ = AuthGuardRuntime._api(
                external_api_port,
                f"/api/v1/{config.NAMESPACE_ID}/agent-graphs",
                "",
            )
            if status != 401:
                raise RuntimeError(
                    "direct external Flowgent API without AuthGuard context did not fail closed: "
                    f"HTTP {status}"
                )
        with AuthGuardRuntime._forward(
            flowgent_namespace, f"{config.RELEASE_NAME}-web", 8080
        ) as web_port:
            status, _, _ = AuthGuardRuntime._api(
                web_port,
                f"/api/v1/{config.NAMESPACE_ID}/agent-graphs",
                "",
                headers={"Host": APPLICATION_HOST},
            )
            if status != 401:
                raise RuntimeError(
                    "direct Web NodePort API path bypassed the protected Flowgent listener: "
                    f"HTTP {status}"
                )
        scope_result = (
            "action/resource SQL scope + "
            if verify_resource_scope
            else "pre-import identity/edge bootstrap + "
        )
        print(
            "  AuthGuard E2E passed: Application metadata + Hosted Login + LDAP "
            f"discovery/materialization + GitHub OAuth + {scope_result}"
            "standalone password acceptance login + gateway/direct-port fail-closed"
        )


class AuthGuardDeployer(BaseDeployer):
    """Configure and verify the optional AuthGuard middleware subchart."""

    component = "authguard"

    def __init__(
        self,
        context: VerificationContext,
        *,
        pg_host: str,
        pg_port: str,
        pg_user: str,
        pg_password: str,
    ) -> None:
        super().__init__(context)
        self.namespace = config.AUTHGUARD_NAMESPACE
        self.release = config.AUTHGUARD_RELEASE_NAME
        self.pg_host = pg_host
        self.pg_port = pg_port
        self.pg_user = pg_user
        self.pg_password = pg_password
        self.values: dict = {}

    def deploy(self) -> None:
        self.values = self.step(
            "prepare LDAP, GitHub identity, Redis, and AuthGuard values",
            lambda: AuthGuardRuntime.prepare(
                self.namespace,
                self.pg_host,
                self.pg_port,
                self.pg_user,
                self.pg_password,
            ),
        )
        self.step(
            "install isolated AuthGuard middleware release",
            lambda: AuthGuardRuntime.install_or_upgrade(
                self.release, self.namespace, self.values
            ),
        )
        self.step(
            "publish least-privilege adapter secret to Flowgent namespace",
            lambda: AuthGuardRuntime.sync_adapter_secret(
                self.namespace, self.context.namespace
            ),
        )

    def verify(self, *, resource_scope: bool = True) -> None:
        self.step(
            "verify LDAP federation, GitHub authentication, Envoy, and resource policy",
            lambda: AuthGuardRuntime.bootstrap_and_verify(
                self.namespace,
                flowgent_namespace=self.context.namespace,
                mock_github_namespace=config.MOCK_GITHUB_NAMESPACE,
                verify_resource_scope=resource_scope,
            ),
        )
