"""Isolated AuthGuard + LDAP + GitHub OAuth integration for Flowgent E2E."""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import secrets
import socket
import ssl
import subprocess
import time
from urllib import error, parse, request
from contextlib import contextmanager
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
from verifier.infra._account import next_totp, totp
from verifier.infra._kubernetes import (
    AUTHGUARD_IMAGE,
    AUTHGUARD_WEB_IMAGE,
    KubernetesImageManager,
)

LDAP_IMAGE = E2EImagesDefinitions.get("ldap")
AUTH_SECRET = "authguard-e2e-material"
AUTHN_SECRET = "authguard-authn-secrets"
AUTHZ_SECRET = "authguard-authz-secrets"
POLICY_API_KEY = "AG_AUTHZ_API_KEY"
GATEWAY_PUBLIC_KEY = "AUTHGUARD_TOKEN_PUBLIC_KEY_BASE64"
SCOPE_HMAC_KEY = "AUTHGUARD_ACCESS_CONTEXT_HMAC_KEY"
TLS_TUNNELS: dict[int, ssl.SSLContext] = {}
ADAPTER_SECRET = "authguard-adapter"
ACCEPTANCE_SECRET = "acceptance-credentials"
NATIVE_ACCEPTANCE_SECRET = "password-acceptance-credentials"
TOTP_KEY_ENV = "AG_AUTHN_PASSWORD_TOTP_KEY_BASE64"
AUTHGUARD_NAME = "authguard"
ACCEPTANCE_USERNAME = "flowgent-admin"
ACCEPTANCE_DISPLAY_NAME = "Flowgent Acceptance Administrator"
ROW_READER_USERNAME = "flowgent-row-reader"
ROW_SCOPE_GRAPH = "authguard-row-scope-proof"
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
GATEWAY_LISTENER_PORT = 28080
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
        return username, password

    @staticmethod
    def _ldap_config(bind_password: str, acceptance: tuple[str, str] | None = None) -> str:
        password_hash = hashlib.sha256(bind_password.encode()).hexdigest()
        directory = yaml.safe_load(
            (
                config.USE_CASE_DIR / "deploy/mock-ldap-service/source/directory.yaml"
            ).read_text()
        )
        users = directory["users"]
        users.append([ROW_READER_USERNAME, "Flowgent Row Reader", 1902, 5500, "Security Test"])
        if acceptance:
            users.append([acceptance[0], ACCEPTANCE_DISPLAY_NAME, 1901, 5501, "Global Security"])
        blocks = [
            '[ldap]\n  enabled = true\n  listen = "0.0.0.0:389"',
            "[ldaps]\n  enabled = false",
            "[behaviors]\n  IgnoreCapabilities = true",
            '[backend]\n  datastore = "config"\n  baseDN = "dc=example,dc=org"\n  nameformat = "cn"\n  groupformat = "ou"',
        ]
        for name, display, uid, gid, department in users:
            digest = hashlib.sha256(acceptance[1].encode()).hexdigest() if acceptance and name == acceptance[0] else password_hash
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
                        f'  passsha256 = "{digest}"',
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
    def _role_payload(values: dict[str, str]) -> str:
        return "".join(f"{key}={value}\n" for key, value in values.items())

    @staticmethod
    def _encoded_public(private_key: str) -> str:
        key = serialization.load_pem_private_key(private_key.encode(), password=None)
        return base64.b64encode(
            key.public_key().public_bytes(
                serialization.Encoding.PEM,
                serialization.PublicFormat.SubjectPublicKeyInfo,
            )
        ).decode()

    @staticmethod
    def _persist_secret(namespace: str, name: str, data: dict[str, str]) -> None:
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
    def _ensure_secret(
        namespace: str, pg_password: str, github_ca: str
    ) -> tuple[str, str]:
        material = AuthGuardRuntime._existing_secret_data(namespace, AUTH_SECRET)
        bind_password = material.get("AG_LDAP_BIND_PASSWORD") or secrets.token_urlsafe(
            36
        )
        hmac_key = material.get(SCOPE_HMAC_KEY) or secrets.token_urlsafe(48)
        api_key = material.get(POLICY_API_KEY) or secrets.token_urlsafe(48)
        redis_password = material.get("redis-password") or secrets.token_urlsafe(36)
        authn = AuthGuardRuntime._existing_secret_data(namespace, AUTHN_SECRET)
        authz = AuthGuardRuntime._existing_secret_data(namespace, AUTHZ_SECRET)

        def current(bundle, key):
            return dict(
                line.split("=", 1)
                for line in bundle.get("env", "").splitlines()
                if "=" in line
            ).get(key)

        private_b64 = current(authn, "AG_AUTHN_CANONICAL_TOKEN_PRIVATE_KEY_BASE64")
        jwks = material.get("canonical-jwks")
        if not private_b64 or not jwks:
            private_key, jwks = AuthGuardRuntime._session_key_and_jwks()
            private_b64 = base64.b64encode(private_key.encode()).decode()
        canonical_public = AuthGuardRuntime._encoded_public(
            base64.b64decode(private_b64).decode()
        )
        resign_b64 = current(authz, "AG_AUTHN_RESIGN_PRIVATE_KEY_BASE64")
        if not resign_b64:
            resign_key, _ = AuthGuardRuntime._session_key_and_jwks()
            resign_b64 = base64.b64encode(resign_key.encode()).decode()
        resign_public = AuthGuardRuntime._encoded_public(
            base64.b64decode(resign_b64).decode()
        )
        common = {"AUTHGUARD__STORAGE__POSTGRES__PASSWORD": pg_password}
        AuthGuardRuntime._persist_secret(
            namespace,
            AUTHN_SECRET,
            {
                "env": AuthGuardRuntime._role_payload(
                    common
                    | {
                        "AG_AUTHN_CANONICAL_TOKEN_PRIVATE_KEY_BASE64": private_b64,
                        "AG_AUTHN_OAUTH2_GITHUB_SECRET": GITHUB_CLIENT_SECRET,
                        "AG_AUTHN_OAUTH2_GITHUB_TLS_CA": base64.b64encode(
                            github_ca.encode()
                        ).decode(),
                        "AG_AUTHN_LDAP_BIND_PASSWORD": bind_password,
                        TOTP_KEY_ENV: current(authn, TOTP_KEY_ENV)
                        or base64.b64encode(secrets.token_bytes(32)).decode(),
                    }
                )
            },
        )
        AuthGuardRuntime._persist_secret(
            namespace,
            AUTHZ_SECRET,
            {
                "env": AuthGuardRuntime._role_payload(
                    common
                    | {
                        POLICY_API_KEY: api_key,
                        "AG_AUTHN_RESIGN_PRIVATE_KEY_BASE64": resign_b64,
                        "AG_AUTHZ_CANONICAL_TOKEN_PUBLIC_KEY_BASE64": canonical_public,
                        "AG_AUTHZ_SCOPE_HMAC_KEY": hmac_key,
                        "AG_AUTHZ_LDAP_BIND_PASSWORD": bind_password,
                    }
                )
            },
        )
        AuthGuardRuntime._persist_secret(
            namespace,
            AUTH_SECRET,
            {
                "AG_LDAP_BIND_PASSWORD": bind_password,
                POLICY_API_KEY: api_key,
                SCOPE_HMAC_KEY: hmac_key,
                GATEWAY_PUBLIC_KEY: resign_public,
                "redis-password": redis_password,
                "canonical-jwks": jwks,
            },
        )
        return AUTH_SECRET, bind_password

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
        authguard_namespace: str, bind_password: str
    ) -> None:
        from verifier.infra._ldap import LDAPDeployment

        if not bind_password:
            bind_password = AuthGuardRuntime._secret_value(
                authguard_namespace, "AG_LDAP_BIND_PASSWORD"
            )
        LDAPDeployment.deploy(
            authguard_namespace,
            AuthGuardRuntime._ldap_config(
                bind_password,
                AuthGuardRuntime._ensure_acceptance_credentials(authguard_namespace),
            ),
        )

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
            f"https://{MOCK_GITHUB_NAME}.{config.MOCK_GITHUB_NAMESPACE}.svc.cluster.local:8080"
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
            },
            "backend-apps": {"flowgent": AuthGuardRuntime.application_registration()},
            "authn": {
                "canonical": {
                    "token": {
                        "issuer": AUTHN_ISSUER,
                        "audience": AUDIENCE,
                        "partition": "prod",
                        "ttl": "30m",
                        "private_key_base64": "${AG_AUTHN_CANONICAL_TOKEN_PRIVATE_KEY_BASE64}",
                    }
                },
                "resign": {
                    "enabled": True,
                    "private_key_base64": "${AG_AUTHN_RESIGN_PRIVATE_KEY_BASE64}",
                },
                "standalone": {
                    "password": {
                        "enabled": True,
                        "registration": {
                            "public": {"enabled": False},
                            "invitation": {"enabled": True},
                        },
                        "totp": {
                            "enabled": True,
                            "credential_encryption_key_base64": "${" + TOTP_KEY_ENV + "}",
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
                    }
                },
                "federation": {
                    "ldap": {
                        "enabled": True,
                        "url": ldap_url,
                        "base_dn": "dc=example,dc=org",
                        "bind_dn": "cn=svc-authguard,ou=Users,dc=example,dc=org",
                        "bind_password": "${AG_AUTHN_LDAP_BIND_PASSWORD}",
                        "user_filter": "(cn={login})",
                        "subject_attribute": "uidNumber",
                        "display_name_attribute": "displayName",
                        "allow_insecure": True,
                    },
                    "oauth2": {
                        "static_providers": [
                            {
                                "id": "github",
                                "enabled": True,
                                "client_id": GITHUB_CLIENT_ID,
                                "secret_ref": "AG_AUTHN_OAUTH2_GITHUB_SECRET",
                                "tls": {
                                    "enabled": True,
                                    "trust_ca_cert_base64": "${AG_AUTHN_OAUTH2_GITHUB_TLS_CA}",
                                },
                                "callback_url": f"{AUTHN_ISSUER}/auth/federation/oauth2/github/callback",
                                "authorization": {
                                    "endpoint": f"{mock_url}/github/login/oauth/authorize",
                                    "scopes": ["read:user", "user:email"],
                                },
                                "token": {
                                    "endpoint": f"{mock_url}/github/login/oauth/access_token",
                                    "method": "POST",
                                    "headers": {"accept": "application/json"},
                                },
                                "identity": {
                                    "endpoint": f"{mock_url}/github/user",
                                    "subject": "$.id",
                                    "username": "$.login",
                                    "email": "$.email",
                                    "trusted_claims": {"tenant_id": "$.tenant_id"},
                                },
                            }
                        ]
                    },
                },
            },
            "storage": {
                "provider": "Postgres",
                "postgres": {
                    "url": postgres_url,
                    "username": pg_user,
                    "max_connections": 10,
                },
            },
            "cache": {
                "provider": "Redis",
                "redis": {
                    "nodes": [redis_url],
                    "username": "default",
                    "key_prefix": f"{config.RESOURCE_PREFIX}:authguard",
                },
            },
            "mgmt": {"otel": {"enabled": False}},
            "authz": {
                "policy": {
                    "enabled": True,
                    "environment": "prod",
                    "public_key_base64": "${AG_AUTHZ_CANONICAL_TOKEN_PUBLIC_KEY_BASE64}",
                },
                "scope_delivery": {
                    "direct_context_hmac_key": "${AG_AUTHZ_SCOPE_HMAC_KEY}"
                },
                "principal_discovery": {
                    "ldap": {
                        "enabled": True,
                        "url": ldap_url,
                        "base_dn": "dc=example,dc=org",
                        "allow_insecure": True,
                        "auth": {
                            "bind_dn": "cn=svc-authguard,ou=Users,dc=example,dc=org",
                            "bind_password": "${AG_AUTHZ_LDAP_BIND_PASSWORD}",
                        },
                        "user": {
                            "object_filter": "(objectClass=posixAccount)",
                            "id_attribute": "uidNumber",
                            "name_attribute": "cn",
                            "display_name_attribute": "displayName",
                            "email_attribute": "mail",
                            "search_attributes": ["cn", "mail", "uidNumber"],
                        },
                        "group": {
                            "object_filter": "(objectClass=posixGroup)",
                            "id_attribute": "gidNumber",
                            "name_attribute": "ou",
                            "display_name_attribute": "ou",
                            "search_attributes": ["ou", "gidNumber"],
                        },
                    }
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
            "return_uris": [f"https://{host}/**" for host in hosts]
            + [f"{AUTHN_ISSUER}/**"],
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
        if not KubernetesImageManager.import_authguard():
            raise RuntimeError("isolated AuthGuard image is unavailable")
        if not KubernetesImageManager.import_authguard_web():
            raise RuntimeError("isolated AuthGuard Web image is unavailable")
        from verifier.infra._mock_github import MockGitHubDeployment

        AuthGuardDeployer.prepare_business_issuer(config.MOCK_GITHUB_NAMESPACE)
        MockGitHubDeployment.deploy(config.MOCK_GITHUB_NAMESPACE)
        github_ca = AuthGuardRuntime._tls_ca(
            config.MOCK_GITHUB_NAMESPACE, MockGitHubDeployment.TLS_SECRET
        )
        secret_name, bind_password = AuthGuardRuntime._ensure_secret(
            namespace, pg_password, github_ca
        )
        AuthGuardRuntime._ensure_acceptance_credentials(namespace)
        AuthGuardRuntime._reset_authguard_schema()
        AuthGuardRuntime._persist_secret(
            namespace, NATIVE_ACCEPTANCE_SECRET,
            {"email": "", "password": "", "totp-secret": "", "totp-counter": "0"},
        )
        AuthGuardRuntime._ensure_support(namespace, bind_password)
        jwks = AuthGuardRuntime._secret_value(namespace, "canonical-jwks")
        return {
            "application": {"enabled": False},
            "postgresql": {"enabled": False},
            "emqx": {"enabled": False},
            "redis": {"enabled": False},
            "jaeger": {"enabled": False},
            "prometheus": {"enabled": False},
            "global": {
                "authguard": {
                    "themeConfigMap": "authguard-theme-v1",
                    "themeRevision": "1",
                }
            },
            "authguard": {
                "server": {
                    "enabled": True,
                    "fullnameOverride": AUTHGUARD_NAME,
                    "secrets": {
                        "provider": "kubernetes",
                        "kubernetes": {
                            "authnSecretName": AUTHN_SECRET,
                            "authzSecretName": AUTHZ_SECRET,
                        },
                    },
                    "redis_cluster": {
                        "enabled": True,
                        "fullnameOverride": AUTHGUARD_REDIS_NAME,
                        "existingSecret": secret_name,
                        "existingSecretPasswordKey": "redis-password",
                        "cluster": {"nodes": 3, "replicas": 0},
                        "redis": {
                            "resources": {
                                "requests": {"cpu": "10m", "memory": "48Mi"},
                                "limits": {"cpu": "250m", "memory": "192Mi"},
                            }
                        },
                    },
                    "postgresql": {"enabled": False},
                    "certmanager": {"enabled": False},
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
                                "httpPort": GATEWAY_LISTENER_PORT + 1,
                                "tls": {"port": GATEWAY_LISTENER_PORT},
                                "certs": {"ipAddresses": ["127.0.0.1"]},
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
                        "authn": {
                            "enabled": True,
                            "replicaCount": 1,
                            "image": {
                                "repository": AUTHGUARD_IMAGE.rsplit(":", 1)[0],
                                "tag": AUTHGUARD_IMAGE.rsplit(":", 1)[1],
                                "pullPolicy": "Never",
                            },
                            "canonical_jwt": {
                                "local_jwks": {
                                    "inline": jwks,
                                    "existing_config_map": "",
                                },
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
                }
            },
        }

    @staticmethod
    def sync_adapter_secret(source_namespace: str, target_namespace: str) -> str:
        AuthGuardRuntime._ensure_namespace(target_namespace, "flowgent")
        AuthGuardRuntime._persist_secret(
            target_namespace,
            ADAPTER_SECRET,
            {
                key: AuthGuardRuntime._secret_value(source_namespace, key)
                for key in (SCOPE_HMAC_KEY, GATEWAY_PUBLIC_KEY)
            }
            | {
                "ca.crt": AuthGuardRuntime._tls_ca(
                    source_namespace, f"{AUTHGUARD_NAME}-authz-tls"
                )
            },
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
        chart = str(config.HELM_CHART)
        with E2EProcessHelper.private_file(json.dumps(values)) as values_file:
            rendered = subprocess.run(
                ["helm", "template", release, chart, "-n", namespace, "-f", str(values_file)],
                check=True, capture_output=True, text=True, timeout=60,
            )
            pki = [item for item in yaml.safe_load_all(rendered.stdout)
                   if item and item.get("apiVersion") == "cert-manager.io/v1"]
            for document in pki:
                document.setdefault("metadata", {}).setdefault("namespace", namespace)
                AuthGuardRuntime._apply(document)
            if pki:
                subprocess.run(
                    ["kubectl", "-n", namespace, "wait", "--for=condition=Ready",
                     "certificate", "-l", f"app.kubernetes.io/instance={release}", "--timeout=120s"],
                    check=True, timeout=130,
                )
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
        print(f"  AuthGuard release ready: {namespace}/{release}")

    @staticmethod
    def _tls_ca(namespace: str, name: str) -> str:
        result = subprocess.run(
            [
                "kubectl",
                "-n",
                namespace,
                "get",
                "secret",
                name,
                "-o",
                "jsonpath={.data.ca\\.crt}",
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=20,
        )
        return base64.b64decode(result.stdout, validate=True).decode()

    @staticmethod
    @contextmanager
    def _forward(
        namespace: str, service: str, remote_port: int, *, tls_secret: str | None = None
    ):
        with E2EKubernetesDeployer.port_forward(
            namespace, f"service/{service}", remote_port
        ) as port:
            if tls_secret:
                TLS_TUNNELS[port] = ssl.create_default_context(
                    cadata=AuthGuardRuntime._tls_ca(namespace, tls_secret)
                )
            try:
                yield port
            finally:
                TLS_TUNNELS.pop(port, None)

    @staticmethod
    def _tunnel_url(port: int, path: str) -> str:
        return f"{'https' if port in TLS_TUNNELS else 'http'}://127.0.0.1:{port}{path}"

    @staticmethod
    def _api(
        port: int,
        path: str,
        token: str,
        method: str = "GET",
        payload: dict | None = None,
        headers: dict | None = None,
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
            AuthGuardRuntime._tunnel_url(port, path),
            data=body,
            method=method,
            headers=request_headers,
        )
        try:
            with request.urlopen(
                req, timeout=20, context=TLS_TUNNELS.get(port)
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
        password_credentials: tuple[str, str, str] | None = None,
    ) -> tuple[str, str]:
        """Complete the real AS ceremony and S256 code exchange over a private tunnel."""

        class NoRedirect(request.HTTPRedirectHandler):
            def redirect_request(self, *_):
                return None

        def opener_with_ca(context):
            return request.build_opener(
                NoRedirect(), request.HTTPSHandler(context=context)
            )

        opener = opener_with_ca(TLS_TUNNELS.get(authn_port))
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
                AuthGuardRuntime._tunnel_url(authn_port, path),
                data=body,
                headers=headers,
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

        if password_credentials is not None:
            login, password, proof = password_credentials
            status, _, ceremony = send(
                "/auth/password/verify",
                payload={"login": login, "password": password, "totp": proof},
            )
            if status != 200 or ceremony.get("principal", {}).get("amr") != [
                "pwd",
                "otp",
            ]:
                raise RuntimeError(f"Password and TOTP login failed: HTTP {status}")
        elif credentials is not None:
            username, password = credentials
            status, _, ceremony = send(
                "/auth/federation/ldap/verify",
                payload={"login": username, "password": password},
            )
            if status != 200 or "accessToken" in ceremony:
                raise RuntimeError(f"LDAP AS ceremony failed: HTTP {status}")
        else:
            status, redirect_headers, _ = send("/auth/federation/oauth2/github/connect")
            if status not in (302, 303) or mock_port is None:
                raise RuntimeError(f"GitHub federation connect failed: HTTP {status}")
            provider = parse.urlsplit(redirect_headers["Location"])
            try:
                opener_with_ca(TLS_TUNNELS[mock_port]).open(
                    AuthGuardRuntime._tunnel_url(
                        mock_port, provider.path + "?" + provider.query
                    ),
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
                namespace,
                f"{AUTHGUARD_NAME}-authn",
                8082,
                tls_secret=f"{AUTHGUARD_NAME}-authn-tls",
            ) as authn_port,
            AuthGuardRuntime._forward(
                mock_github_namespace, MOCK_GITHUB_NAME, 8080, tls_secret="mock-github-tls"
            ) as mock_port,
        ):
            return AuthGuardRuntime._browser_login(authn_port, mock_port=mock_port)

    @staticmethod
    def _ldap_login(namespace: str) -> tuple[str, str]:
        credentials = AuthGuardRuntime._ensure_acceptance_credentials(namespace)
        with AuthGuardRuntime._forward(
            namespace,
            f"{AUTHGUARD_NAME}-authn",
            8082,
            tls_secret=f"{AUTHGUARD_NAME}-authn-tls",
        ) as port:
            return AuthGuardRuntime._browser_login(port, credentials=credentials)

    @staticmethod
    def _enroll_native_account(authn_port: int, authz_port: int, api_token: str) -> dict:
        display_name = "Flowgent Password Acceptance"
        email = f"flowgent-{uuid.uuid4().hex[:12]}@example-corp.example"
        password = secrets.token_urlsafe(24)
        status, _, invitation = AuthGuardRuntime._api(
            authz_port, "/api/v1/principal-invitations", api_token, "POST",
            {"email": email, "display_name": display_name},
        )
        if status != 201:
            raise RuntimeError(f"Acceptance invitation failed: HTTP {status}")
        code = parse.parse_qs(parse.urlsplit(invitation["invitation_url"]).fragment)["code"][0]
        headers = {"Host": parse.urlsplit(AUTHN_ISSUER).netloc}
        status, _, challenge = AuthGuardRuntime._api(
            authn_port, "/auth/password/activation/challenge", "", "POST",
            {"code": code, "password": password, "displayName": display_name}, headers,
        )
        if status != 200 or challenge.get("existingTotp") or not challenge.get("secret"):
            raise RuntimeError(f"Acceptance activation challenge failed: HTTP {status}")
        factor = challenge["secret"]
        counter = int(time.time()) // 30 - 1
        status, response_headers, activated = AuthGuardRuntime._api(
            authn_port, "/auth/password/activation/verify", "", "POST",
            {"challengeId": challenge["challengeId"], "totp": totp(factor, counter)},
            headers,
        )
        principal = activated.get("principal", {})
        if (
            status != 200
            or principal.get("principalId") != invitation["principal"]["id"]
            or principal.get("amr") != ["pwd", "otp"]
            or "accessToken" in activated
            or "access_token" in activated
            or "authguard_sso=" not in response_headers.get("Set-Cookie", "")
        ):
            raise RuntimeError(f"Acceptance activation failed: HTTP {status}")
        return {"email": email, "password": password, "totp-secret": factor,
                "totp-counter": str(counter)}

    @staticmethod
    def native_password_login(
        authn_port: int, authz_port: int, api_token: str, account: dict, persist
    ) -> tuple[str, str]:
        if not account.get("totp-secret"):
            account = AuthGuardRuntime._enroll_native_account(authn_port, authz_port, api_token)
            persist(account)
        counter, proof = next_totp(account["totp-secret"], int(account["totp-counter"]))
        result = AuthGuardRuntime._browser_login(
            authn_port, password_credentials=(account["email"], account["password"], proof)
        )
        persist(account | {"totp-counter": str(counter)})
        return result

    @staticmethod
    def _install_policy(
        port: int,
        api_token: str,
        principal_id: str,
        acceptance_principal_id: str | None = None,
        row_reader_principal_id: str | None = None,
        *,
        password_principal_id: str | None = None,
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
        base = "urn:iam:prod:flowgent:flowgent-api:api/v1"
        namespace_rows = f"{base}/{config.NAMESPACE_ID}"
        # A role with no resource restriction inherits its policies' boundaries.
        all_rows = None
        graphs = f"{base}/*/graphs/**"
        read, graph_list = "flowgent.api.read.get", "flowgent.api.read.graphs"
        methods = {
            read: "GET",
            "flowgent.api.read.head": "HEAD",
            "flowgent.api.operate.post": "POST",
            "flowgent.api.operate.put": "PUT",
            "flowgent.api.operate.patch": "PATCH",
            "flowgent.api.delete": "DELETE",
        }
        policies = [
            {"scope": scope, "method": method, "urn": f"{base}/{{namespace}}/**"}
            for scope, method in methods.items()
        ]
        policies.append(
            {
                "scope": graph_list,
                "method": "GET",
                "urn": graphs,
                "resource_filter": {
                    "selector": "orh_agent_graph",
                    "key_map": {"graphs": "name"},
                },
            }
        )
        policies.extend(
            [
                policy | {"version": 2, "statements": [{"effect": "DENY"}]}
                for policy in (policies[0], policies[-1])
            ]
        )
        status, _, published = AuthGuardRuntime._api(
            port,
            "/api/v1/policy",
            api_token,
            "PUT",
            {
                "schemaVersion": "v1",
                "kind": "Policy",
                "policyVersion": "v1",
                "metadata": {
                    "name": "flowgent-e2e-policy",
                    "description": "Flowgent fixture policy",
                },
                "data": {"policies": policies},
            },
        )
        if status != 200:
            raise RuntimeError(
                f"Publish Flowgent policy manifest failed: HTTP {status}"
            )
        status, _, published = AuthGuardRuntime._api(
            port, "/api/v1/policy?published=true", api_token
        )
        if status != 200:
            raise RuntimeError(f"List published Flowgent policies failed: HTTP {status}")
        ids = {
            (item["scope"], item["version"]): item["id"]
            for item in published["policies"]
        }
        status, _, existing = AuthGuardRuntime._api(
            port, "/api/v1/roles?published=true", api_token
        )
        if status != 200:
            raise RuntimeError(f"List AuthGuard fixture roles failed: HTTP {status}")
        roles = {item["name"]: item["id"] for item in existing.get("roles", [])}
        read_scopes = [
            scope for scope in methods if scope.startswith("flowgent.api.read.")
        ] + [graph_list]
        operate_scopes = read_scopes + [
            scope for scope in methods if scope.startswith("flowgent.api.operate.")
        ]
        names = {
            "global-platform-security": (
                "Global Platform Security Administrator",
                list(methods) + [graph_list],
                all_rows,
            ),
            "security-automation-owners": (
                "Security Automation Owner",
                list(methods) + [graph_list],
                f"{namespace_rows}/**",
            ),
            "emea-appsec": (
                "Application Security Analyst",
                operate_scopes,
                f"{namespace_rows}/**",
            ),
            "global-model-risk": (
                "Independent Model Risk Approver",
                operate_scopes,
                all_rows,
            ),
            "global-regulatory-audit": ("Regulatory Auditor", read_scopes, all_rows),
        }

        def role(name, scopes, version=1):
            if name not in roles:
                status, _, created = AuthGuardRuntime._api(
                    port,
                    "/api/v1/roles",
                    api_token,
                    "POST",
                    {
                        "name": name,
                        "policy_ids": [ids[(scope, version)] for scope in scopes],
                    },
                )
                if status != 201:
                    raise RuntimeError(f"Publish role {name} failed: HTTP {status}")
                roles[name] = created["id"]
            return roles[name]

        def bind(principal, role_id, urn, conditions=None):
            payload = {
                "principal_id": principal,
                "role_id": role_id,
                "resource_urn": urn,
            }
            if conditions:
                payload["conditions"] = conditions
            status, _, problem = AuthGuardRuntime._api(
                port, "/api/v1/role-bindings", api_token, "POST", payload
            )
            if status not in (201, 409):
                raise RuntimeError(
                    f"Publish Flowgent role binding failed: HTTP {status} ({problem.get('code', 'unknown error')})"
                )

        for group, (name, scopes, restriction) in names.items():
            bind(
                groups[group],
                role(name, scopes),
                restriction,
                {"subject": {"mfa": True}} if group == "global-model-risk" else None,
            )
        regular = role("Flowgent GitHub OAuth User", list(methods) + [graph_list])
        bind(principal_id, regular, f"{namespace_rows}/**")
        if row_reader_principal_id:
            general_reader = role("Flowgent Resource Reader", [read])
            list_reader = role("Flowgent Scoped Graph List", [graph_list])
            denied_item = role("Flowgent Restricted Graph Item", [read], 2)
            denied_row = role("Flowgent Restricted Graph Row", [graph_list], 2)
            bind(row_reader_principal_id, general_reader, f"{namespace_rows}/**")
            bind(
                row_reader_principal_id,
                list_reader,
                f"{namespace_rows}/graphs/{ROW_SCOPE_GRAPH}",
            )
            bind(
                row_reader_principal_id,
                denied_item,
                f"{namespace_rows}/agent-graphs/security-autonomy-fixer",
            )
            bind(
                row_reader_principal_id,
                denied_row,
                f"{namespace_rows}/graphs/security-autonomy-fixer",
            )
        for acceptance in (acceptance_principal_id, password_principal_id):
            if acceptance:
                admin = names["global-platform-security"]
                bind(acceptance, role(admin[0], admin[1]), f"{namespace_rows}/**")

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
    def ensure_row_scope_fixture(port: int) -> None:
        base = f"/api/v1/{config.NAMESPACE_ID}/agent-graphs"
        status, _, _ = AuthGuardRuntime._api(port, f"{base}/{ROW_SCOPE_GRAPH}", "")
        if status == 200:
            return
        if status != 404:
            raise RuntimeError(f"Read row-scope graph fixture failed: HTTP {status}")
        status, _, _ = AuthGuardRuntime._api(
            port,
            base,
            "",
            "POST",
            {
                "name": ROW_SCOPE_GRAPH,
                "kind": "graph",
                "description": "AuthGuard row-scope proof",
                "nodes": [{"id": "noop", "kind": "noop"}],
                "edges": [],
                "runtime_mode": "session",
            },
        )
        if status != 201:
            raise RuntimeError(f"Create row-scope graph fixture failed: HTTP {status}")

    @staticmethod
    def _verify_https_listener(tls_port: int) -> None:
        for context, hostname in (
            (ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT), BROWSER_HOST),
            (TLS_TUNNELS[tls_port], "unregistered.invalid"),
        ):
            try:
                with socket.create_connection(
                    ("127.0.0.1", tls_port), timeout=5
                ) as connection:
                    with context.wrap_socket(connection, server_hostname=hostname):
                        raise AssertionError(
                            "Gateway accepted invalid certificate trust or hostname"
                        )
            except ssl.SSLCertVerificationError:
                pass

        connection = http.client.HTTPConnection("127.0.0.1", tls_port, timeout=5)
        try:
            connection.request("GET", "/.well-known/authn.json")
            if connection.getresponse().status != 400:
                raise AssertionError(
                    "Plaintext request reached the HTTPS Gateway listener"
                )
        except (ConnectionError, http.client.RemoteDisconnected):
            pass
        finally:
            connection.close()

    @staticmethod
    def _verify_https_redirect(port: int) -> None:
        path = "/auth/password/verify"
        query = "transport=redirect"
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            connection.request("POST", f"{path}?{query}", headers={"Host": BROWSER_HOST})
            response = connection.getresponse()
            location = parse.urlsplit(response.getheader("Location", ""))
            if response.status != 308 or (
                location.scheme, location.hostname, location.path, location.query
            ) != ("https", BROWSER_HOST, path, query):
                raise AssertionError("HTTP Gateway did not preserve the request in its HTTPS redirect")
        finally:
            connection.close()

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
        acceptance_token, acceptance_principal_id = AuthGuardRuntime._ldap_login(
            namespace
        )
        row_token = ""
        row_principal_id = None
        if verify_resource_scope:
            password = AuthGuardRuntime._secret_value(
                namespace, "AG_LDAP_BIND_PASSWORD"
            )
            with AuthGuardRuntime._forward(
                namespace,
                f"{AUTHGUARD_NAME}-authn",
                8082,
                tls_secret=f"{AUTHGUARD_NAME}-authn-tls",
            ) as port:
                row_token, row_principal_id = AuthGuardRuntime._browser_login(
                    port, credentials=(ROW_READER_USERNAME, password)
                )
        api_token = AuthGuardRuntime._secret_value(namespace, POLICY_API_KEY)
        authz_service = AUTHGUARD_NAME
        with (
            AuthGuardRuntime._forward(
                namespace, authz_service, 9090, tls_secret=f"{AUTHGUARD_NAME}-authz-tls"
            ) as authz_port,
            AuthGuardRuntime._forward(
                namespace,
                f"{AUTHGUARD_NAME}-authn",
                8082,
                tls_secret=f"{AUTHGUARD_NAME}-authn-tls",
            ) as authn_port,
        ):
            (
                password_token,
                password_principal_id,
            ) = AuthGuardRuntime.native_password_login(
                authn_port,
                authz_port,
                api_token,
                AuthGuardRuntime._existing_secret_data(
                    namespace, NATIVE_ACCEPTANCE_SECRET
                ),
                lambda account: AuthGuardRuntime._persist_secret(
                    namespace, NATIVE_ACCEPTANCE_SECRET, account
                ),
            )
            AuthGuardRuntime._install_policy(
                authz_port,
                api_token,
                github_principal_id,
                acceptance_principal_id,
                row_principal_id,
                password_principal_id=password_principal_id,
            )

        if verify_resource_scope:
            # Config import intentionally follows Helm deployment in runner.py.
            # Only the post-import scenario may assert against this fixture; the
            # deployment bootstrap still proves the identity and edge contracts.
            with AuthGuardRuntime._forward(
                flowgent_namespace, f"{config.RELEASE_NAME}-apiserver", 9990
            ) as internal_api_port:
                AuthGuardRuntime.ensure_row_scope_fixture(internal_api_port)
                status, _, _ = AuthGuardRuntime._api(
                    internal_api_port,
                    f"/api/v1/{config.NAMESPACE_ID}/agent-graphs/security-autonomy-fixer",
                    "",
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
            namespace,
            service.strip(),
            GATEWAY_LISTENER_PORT,
            tls_secret=f"{AUTHGUARD_NAME}-gateway-tls",
        ) as gateway_port:
            if verify_resource_scope:
                AuthGuardRuntime._verify_https_listener(gateway_port)
                with AuthGuardRuntime._forward(namespace, service.strip(), GATEWAY_LISTENER_PORT + 1) as http_port:
                    AuthGuardRuntime._verify_https_redirect(http_port)
            status, _, metadata = AuthGuardRuntime._api(
                gateway_port,
                "/.well-known/authn.json",
                "",
                headers={"Host": APPLICATION_HOST},
            )
            discovery_status, _, discovery = AuthGuardRuntime._api(
                gateway_port,
                "/.well-known/openid-configuration",
                "",
                headers={"Host": BROWSER_HOST},
            )
            if (
                discovery_status != 200
                or discovery.get("issuer") != AUTHN_ISSUER
                or "S256" not in discovery.get("code_challenge_methods_supported", [])
            ):
                raise RuntimeError(
                    f"Gateway OIDC discovery failed: HTTP {discovery_status}"
                )
            application = metadata.get("bizApp", {})
            if status != 200 or application.get("id") != "flowgent":
                raise RuntimeError(
                    f"AuthN Application metadata failed: HTTP {status} application={application}"
                )
            password = metadata.get("standalone", {}).get("password", {})
            if (
                not metadata.get("federation", {}).get("ldap")
                or not password.get("enabled")
                or not password.get("totp", {}).get("enabled")
                or password.get("registration", {}).get("public", {}).get("enabled")
            ):
                raise RuntimeError(
                    "LDAP and invitation-only password/TOTP must be available"
                )
            status, _, _ = AuthGuardRuntime._api(
                gateway_port,
                f"/api/v1/{config.NAMESPACE_ID}/graphs",
                password_token,
                headers={"Host": APPLICATION_HOST},
            )
            if status != 200:
                raise RuntimeError(
                    f"Password/TOTP session cannot access Flowgent: HTTP {status}"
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
                f"/api/v1/{config.NAMESPACE_ID}/graphs",
                token,
                headers={"Host": APPLICATION_HOST},
            )
            if status != 200:
                raise RuntimeError(
                    f"GitHub -> Envoy -> AuthGuard -> Flowgent request failed: HTTP {status}"
                )
            status, _, _ = AuthGuardRuntime._api(
                gateway_port,
                f"/api/v1/{config.NAMESPACE_ID}/graphs",
                "",
                headers={"Host": APPLICATION_HOST},
            )
            if status not in (401, 403):
                raise RuntimeError(
                    f"anonymous Gateway API request did not fail closed: HTTP {status}"
                )
            if verify_resource_scope:
                status, _, graph_page = AuthGuardRuntime._api(
                    gateway_port,
                    f"/api/v1/{config.NAMESPACE_ID}/graphs",
                    row_token,
                    headers={"Host": APPLICATION_HOST},
                )
                if status != 200:
                    raise RuntimeError(
                        f"Scoped graph collection returned HTTP {status}"
                    )
                graph_items = (
                    graph_page
                    if isinstance(graph_page, list)
                    else graph_page.get("items", [])
                )
                visible_agent_graph_names = {
                    item.get("name")
                    for item in graph_items
                    if isinstance(item, dict)
                }
                if visible_agent_graph_names != {ROW_SCOPE_GRAPH}:
                    raise RuntimeError(f"AuthGuard returned unexpected scoped graphs: {visible_agent_graph_names}")
                status, _, _ = AuthGuardRuntime._api(
                    gateway_port,
                    f"/api/v1/{config.NAMESPACE_ID}/agent-graphs/security-autonomy-fixer",
                    row_token,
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
                        "LDAP acceptance administrator could not access the retained "
                        f"fixture through Envoy/AuthGuard: HTTP {status}"
                    )
            status, _, _ = AuthGuardRuntime._api(
                gateway_port,
                f"/api/v1/{config.RESOURCE_PREFIX}-forbidden/graphs",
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
                f"/api/v1/{config.NAMESPACE_ID}/graphs",
                "invalid",
                headers={"Host": APPLICATION_HOST},
            )
            if status not in (401, 403):
                raise RuntimeError(f"invalid JWT did not fail closed: HTTP {status}")
        with AuthGuardRuntime._forward(
            flowgent_namespace, f"{config.RELEASE_NAME}-apiserver", 9999,
            tls_secret=f"{config.RELEASE_NAME}-apiserver-tls"
        ) as external_api_port:
            status, _, _ = AuthGuardRuntime._api(
                external_api_port,
                f"/api/v1/{config.NAMESPACE_ID}/graphs",
                "",
            )
            if status != 401:
                raise RuntimeError(
                    "direct external Flowgent API without AuthGuard context did not fail closed: "
                    f"HTTP {status}"
                )
        with AuthGuardRuntime._forward(
            flowgent_namespace, f"{config.RELEASE_NAME}-web", 8080,
            tls_secret=f"{config.RELEASE_NAME}-web-tls"
        ) as web_port:
            status, _, _ = AuthGuardRuntime._api(
                web_port,
                f"/api/v1/{config.NAMESPACE_ID}/graphs",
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
            "LDAP password acceptance login + gateway/direct-port fail-closed"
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

    @staticmethod
    def prepare_business_issuer(namespace: str) -> None:
        for kind, name, spec in (
            ("Issuer", "flowgent-edge-selfsigned", {"selfSigned": {}}),
            (
                "Certificate",
                "flowgent-edge-ca",
                {
                    "commonName": "Flowgent E2E CA",
                    "isCA": True,
                    "secretName": "flowgent-edge-ca",
                    "issuerRef": {"name": "flowgent-edge-selfsigned", "kind": "Issuer"},
                },
            ),
            ("Issuer", "flowgent-edge-ca", {"ca": {"secretName": "flowgent-edge-ca"}}),
        ):
            AuthGuardRuntime._apply(
                {
                    "apiVersion": "cert-manager.io/v1",
                    "kind": kind,
                    "metadata": {
                        "name": name,
                        "namespace": namespace,
                        "labels": {"flowgent.io/e2e-owner": config.RESOURCE_PREFIX},
                    },
                    "spec": spec,
                }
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
