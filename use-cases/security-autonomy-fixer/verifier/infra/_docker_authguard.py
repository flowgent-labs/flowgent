"""Docker transport and role credentials for the same pinned AuthGuard contract."""

import base64
import copy
import hashlib
import os
from pathlib import Path

import yaml
from cryptography import x509
from cryptography.hazmat.primitives import serialization

from e2e_util.tls import LocalPKI
from util.constant import E2EOtherDefinitions as config
from verifier.infra._authguard import AuthGuardRuntime, APPLICATION_HOST, AUTHN_ISSUER
from verifier.infra._certificates import CertificateRuntime


def prepare_transport(directory: Path, environment: dict[str, str]) -> None:
    pki = LocalPKI(
        directory / "tls",
        {
            "gateway": ["localhost", APPLICATION_HOST],
            "flowgent": ["flowgent"],
            "web": ["web"],
            "authn": ["authguard-authn"],
            "authz": ["authguard-authz"],
            "authguard-web": ["authguard-web"],
        },
    )
    CertificateRuntime.CA_FILE.parent.mkdir(parents=True, exist_ok=True)
    CertificateRuntime.CA_FILE.write_bytes(pki.ca)
    gateway = x509.load_pem_x509_certificate(
        (directory / "tls/gateway/tls.crt").read_bytes()
    )
    public = gateway.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    os.environ["FLOWGENT_E2E_TLS_SPKI"] = base64.b64encode(
        hashlib.sha256(public).digest()
    ).decode()
    private = environment["AUTHGUARD_RESIGN_PRIVATE_KEY"]
    resign = serialization.load_pem_private_key(private.encode(), password=None)
    environment["AUTHGUARD_TOKEN_PUBLIC_KEY_BASE64"] = base64.b64encode(
        resign.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    ).decode()
    shared = {
        "AUTHGUARD__STORAGE__POSTGRES__PASSWORD": "test",
        "AUTHGUARD__CACHE__REDIS__PASSWORD": environment["AUTHGUARD_REDIS_PASSWORD"],
    }
    roles = {
        "authn": {
            **shared,
            "AG_AUTHN_CANONICAL_TOKEN_PRIVATE_KEY_BASE64": base64.b64encode(
                environment["AUTHGUARD_SESSION_PRIVATE_KEY"].encode()
            ).decode(),
            "AG_AUTHN_PASSWORD_TOTP_KEY_BASE64": environment[
                "AUTHGUARD_PASSWORD_TOTP_KEY_BASE64"
            ],
            "AG_AUTHN_OAUTH2_GITHUB_SECRET": "e2e-flowgent-github-secret",
        },
        "authz": {
            **shared,
            "AG_AUTHN_RESIGN_PRIVATE_KEY_BASE64": base64.b64encode(
                private.encode()
            ).decode(),
            "AG_AUTHZ_API_KEY": environment["AUTHGUARD_API_TOKEN"],
            "AG_AUTHZ_LDAP_BIND_PASSWORD": environment["AUTHGUARD_LDAP_BIND_PASSWORD"],
            "AG_AUTHZ_SCOPE_CONTEXT_HMAC_KEY": environment[
                "AUTHGUARD_ACCESS_CONTEXT_HMAC_KEY"
            ],
        },
    }
    for role, values in roles.items():
        for key, filename in (("CERTIFICATE", "tls.crt"), ("PRIVATE_KEY", "tls.key")):
            values[f"AG_RUNTIME_TLS_{key}_BASE64"] = base64.b64encode(
                (directory / "tls" / role / filename).read_bytes()
            ).decode()
        LocalPKI.write(
            directory / f"{role}.env",
            (
                "\n".join(f"{key}={value}" for key, value in values.items()) + "\n"
            ).encode(),
        )

    document = yaml.safe_load(
        AuthGuardRuntime.runtime_config(
            "",
            "postgres",
            "5432",
            "test",
            mock_url="http://mock-github:8080",
            ldap_url="ldap://ldap:389",
            redis_url="redis://authguard-redis-0:6379",
        )
    )
    document["applications"] = {"flowgent": AuthGuardRuntime.application_registration()}
    (directory / "authguard.yaml").write_text(yaml.safe_dump(document, sort_keys=False))

    envoy = yaml.safe_load((config.CONFIG_DIR / "envoy/envoy.yaml").read_text())
    listener = envoy["static_resources"]["listeners"][0]
    chain = listener["filter_chains"][0]
    chain["transport_socket"] = {
        "name": "envoy.transport_sockets.tls",
        "typed_config": {
            "@type": "type.googleapis.com/envoy.extensions.transport_sockets.tls.v3.DownstreamTlsContext",
            "common_tls_context": {
                "tls_certificates": [
                    {
                        "certificate_chain": {"filename": "/etc/envoy/tls/tls.crt"},
                        "private_key": {"filename": "/etc/envoy/tls/tls.key"},
                    }
                ]
            },
        },
    }
    manager = chain["filters"][0]["typed_config"]
    jwt = next(
        item["typed_config"]
        for item in manager["http_filters"]
        if item["name"] == "envoy.filters.http.jwt_authn"
    )
    jwt["providers"]["authguard"]["issuer"] = AUTHN_ISSUER
    jwt["providers"]["authguard"]["remote_jwks"]["http_uri"][
        "uri"
    ] = "https://authguard-authn:8082/auth/oidc/jwks"
    routes = manager["route_config"]["virtual_hosts"][0]["routes"]
    for path in ("/auth/register", "/auth/activate"):
        route = copy.deepcopy(routes[0])
        route["match"] = {"path": path}
        routes.insert(0, route)
    for cluster in envoy["static_resources"]["clusters"]:
        endpoint = cluster["load_assignment"]["endpoints"][0]["lb_endpoints"][0][
            "endpoint"
        ]
        hostname = endpoint["address"]["socket_address"]["address"]
        cluster["transport_socket"] = {
            "name": "envoy.transport_sockets.tls",
            "typed_config": {
                "@type": "type.googleapis.com/envoy.extensions.transport_sockets.tls.v3.UpstreamTlsContext",
                "sni": hostname,
                "common_tls_context": {
                    "validation_context": {
                        "trusted_ca": {"filename": "/etc/envoy/tls/ca.crt"},
                        "match_typed_subject_alt_names": [
                            {"san_type": "DNS", "matcher": {"exact": hostname}}
                        ],
                    }
                },
            },
        }
    redirect = {
        "name": "e2e-flowgent-https-redirect",
        "address": {"socket_address": {"address": "0.0.0.0", "port_value": 8081}},
        "filter_chains": [
            {
                "filters": [
                    {
                        "name": "envoy.filters.network.http_connection_manager",
                        "typed_config": {
                            "@type": manager["@type"],
                            "stat_prefix": "https_redirect",
                            "route_config": {
                                "name": "redirect",
                                "virtual_hosts": [
                                    {
                                        "name": "redirect",
                                        "domains": ["*"],
                                        "routes": [
                                            {
                                                "match": {"prefix": "/"},
                                                "redirect": {
                                                    "https_redirect": True,
                                                    "port_redirect": config.LOCAL_GATEWAY_PORT,
                                                    "response_code": "PERMANENT_REDIRECT",
                                                },
                                            }
                                        ],
                                    }
                                ],
                            },
                            "http_filters": [
                                {
                                    "name": "envoy.filters.http.router",
                                    "typed_config": {
                                        "@type": "type.googleapis.com/envoy.extensions.filters.http.router.v3.Router"
                                    },
                                }
                            ],
                        },
                    }
                ]
            }
        ],
    }
    envoy["static_resources"]["listeners"].append(redirect)
    (directory / "envoy.yaml").write_text(yaml.safe_dump(envoy, sort_keys=False))
