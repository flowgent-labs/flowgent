"""Cert-manager prerequisite, chart-owned issuance and verified E2E client trust."""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import ssl
import socket
import subprocess
import tarfile
import tempfile
from pathlib import Path

import yaml
from cryptography import x509
from cryptography.hazmat.primitives import serialization

from util.constant import E2EOtherDefinitions as config
from util.images import E2EImagesDefinitions
from util.kubernetes import E2EKubernetesDeployer
from util.process import E2EProcessHelper


class CertificateRuntime:
    ISSUER = "flowgent-ca"
    CONTROLLER = "flowgent-cert-manager"
    CA_FILE = config.REPORTS_DIR / "transport-ca.pem"

    @staticmethod
    def run(*arguments: str) -> str:
        result = subprocess.run(arguments, capture_output=True, text=True, timeout=660)
        if result.returncode:
            raise RuntimeError(f"Certificate operation failed: {result.stderr[-1000:]}")
        return result.stdout

    @classmethod
    def install(cls, namespace: str) -> dict:
        controllers = json.loads(
            cls.run(
                "kubectl",
                "get",
                "deployments",
                "-A",
                "-l",
                "app.kubernetes.io/name=cert-manager",
                "-o",
                "json",
            )
        )["items"]
        resource_namespace = namespace
        if controllers:
            controller = controllers[0]
            arguments = controller["spec"]["template"]["spec"]["containers"][0].get(
                "args", []
            )
            if any(argument.startswith("--namespace=") for argument in arguments):
                raise RuntimeError(
                    "Cross-namespace E2E requires an unrestricted platform cert-manager controller"
                )
            resource_namespace = controller["metadata"]["namespace"]
            for argument in arguments:
                if argument.startswith("--cluster-resource-namespace="):
                    resource_namespace = argument.split("=", 1)[1]
            cls.run(
                "kubectl",
                "rollout",
                "status",
                "deployment/" + controller["metadata"]["name"],
                "-n",
                controller["metadata"]["namespace"],
                "--timeout=300s",
            )
        else:
            values = {
                "fullnameOverride": cls.CONTROLLER,
                "global": {"leaderElection": {"namespace": namespace}},
                "extraArgs": ["--cluster-resource-namespace=" + namespace],
                "crds": {
                    "enabled": subprocess.run(
                        ["kubectl", "get", "crd", "certificates.cert-manager.io"],
                        capture_output=True,
                        timeout=20,
                    ).returncode
                    != 0,
                    "keep": True,
                },
            }
            for component in ("controller", "webhook", "cainjector", "startupapicheck"):
                target = (
                    values
                    if component == "controller"
                    else values.setdefault(component, {})
                )
                image = E2EImagesDefinitions.get("cert-manager-" + component)
                target["image"] = {
                    "repository": image.rsplit(":", 1)[0],
                    "tag": image.rsplit(":", 1)[1],
                    "pullPolicy": "Never",
                }
                target["resources"] = {
                    "requests": {"cpu": "10m", "memory": "32Mi"},
                    "limits": {"cpu": "300m", "memory": "192Mi"},
                }
                E2EImagesDefinitions.ensure_local(image)
            with tempfile.TemporaryDirectory(
                prefix="flowgent-cert-manager-"
            ) as directory:
                archive = next(
                    (config.HELM_CHART / "charts").glob("authguard-charts-*.tgz")
                )
                with tarfile.open(archive) as bundle:
                    member = next(
                        item
                        for item in bundle.getmembers()
                        if "/charts/cert-manager/" in item.name
                        and item.name.endswith("Chart.yaml")
                    )
                    prefix = member.name.removesuffix("Chart.yaml")
                    for item in bundle.getmembers():
                        if item.name.startswith(prefix):
                            bundle.extract(item, directory, filter="data")
                chart = Path(directory) / prefix
                result = E2EKubernetesDeployer.install(
                    cls.CONTROLLER, chart, namespace, values=values, timeout=600
                )
                if not result.passed:
                    raise RuntimeError("cert-manager prerequisite installation failed")
        # A ClusterIssuer shares one authority across the middleware and business namespaces.
        E2EKubernetesDeployer.apply(
            {
                "apiVersion": "cert-manager.io/v1",
                "kind": "Issuer",
                "metadata": {
                    "name": cls.ISSUER + "-bootstrap",
                    "namespace": resource_namespace,
                },
                "spec": {"selfSigned": {}},
            }
        )
        E2EKubernetesDeployer.apply(
            {
                "apiVersion": "cert-manager.io/v1",
                "kind": "Certificate",
                "metadata": {"name": cls.ISSUER, "namespace": resource_namespace},
                "spec": {
                    "isCA": True,
                    "commonName": cls.ISSUER,
                    "secretName": cls.ISSUER,
                    "privateKey": {"algorithm": "RSA", "size": 2048},
                    "issuerRef": {"name": cls.ISSUER + "-bootstrap", "kind": "Issuer"},
                },
            }
        )
        cls.run(
            "kubectl",
            "wait",
            "certificate/" + cls.ISSUER,
            "-n",
            resource_namespace,
            "--for=condition=Ready",
            "--timeout=300s",
        )
        E2EKubernetesDeployer.apply(
            {
                "apiVersion": "cert-manager.io/v1",
                "kind": "ClusterIssuer",
                "metadata": {
                    "name": cls.ISSUER,
                    "labels": {"flowgent.io/e2e-owner": config.RESOURCE_PREFIX},
                },
                "spec": {"ca": {"secretName": cls.ISSUER}},
            }
        )
        cls.run(
            "kubectl",
            "wait",
            "clusterissuer/" + cls.ISSUER,
            "--for=condition=Ready",
            "--timeout=300s",
        )
        ca = E2EKubernetesDeployer.resource("secret", resource_namespace, cls.ISSUER)
        cls.CA_FILE.parent.mkdir(parents=True, exist_ok=True)
        cls.CA_FILE.write_bytes(base64.b64decode(ca["data"]["tls.crt"]))
        return {"name": cls.ISSUER, "kind": "ClusterIssuer", "group": "cert-manager.io"}

    @classmethod
    def prepare(cls, release: str, namespace: str, values: dict) -> None:
        with E2EProcessHelper.private_file(json.dumps(values)) as payload:
            rendered = cls.run(
                "helm",
                "template",
                release,
                str(config.HELM_CHART),
                "-n",
                namespace,
                "-f",
                str(payload),
            )
        resources = [
            item
            for item in yaml.safe_load_all(rendered)
            if item
            and item.get("apiVersion") == "cert-manager.io/v1"
            and item.get("kind") in ("Certificate", "Issuer", "ClusterIssuer")
        ]
        for item in resources:
            metadata = item.setdefault("metadata", {})
            if item["kind"] != "ClusterIssuer":
                metadata.setdefault("namespace", namespace)
            metadata.setdefault("labels", {})["app.kubernetes.io/managed-by"] = "Helm"
            metadata.setdefault("annotations", {}).update(
                {
                    "meta.helm.sh/release-name": release,
                    "meta.helm.sh/release-namespace": namespace,
                }
            )
            E2EKubernetesDeployer.apply(item)
        for item in resources:
            cls.run(
                "kubectl",
                "wait",
                item["kind"].lower() + "/" + item["metadata"]["name"],
                "-n",
                namespace,
                "--for=condition=Ready",
                "--timeout=300s",
            )

    @classmethod
    def context(cls) -> ssl.SSLContext:
        return ssl.create_default_context(cafile=str(cls.CA_FILE))

    @classmethod
    def pin_gateway(cls, namespace: str, secret: str = "authguard-gateway-tls") -> None:
        data = E2EKubernetesDeployer.resource("secret", namespace, secret)["data"]
        cls.CA_FILE.parent.mkdir(parents=True, exist_ok=True)
        cls.CA_FILE.write_bytes(base64.b64decode(data["ca.crt"]))
        certificate = x509.load_pem_x509_certificate(base64.b64decode(data["tls.crt"]))
        public = certificate.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
        )
        os.environ["FLOWGENT_E2E_TLS_SPKI"] = base64.b64encode(
            hashlib.sha256(public).digest()
        ).decode()

    @classmethod
    def verify_gateway(
        cls, namespace: str, service: str, host: str, tls_port: int, http_port: int
    ) -> None:
        with E2EKubernetesDeployer.port_forward(
            namespace, "service/" + service, tls_port
        ) as port:
            for context, hostname in (
                (ssl.create_default_context(), "localhost"),
                (cls.context(), "unregistered.invalid"),
            ):
                try:
                    with socket.create_connection(
                        ("127.0.0.1", port), timeout=5
                    ) as connection:
                        with context.wrap_socket(connection, server_hostname=hostname):
                            raise AssertionError(
                                "Gateway accepted an untrusted CA or mismatched SAN"
                            )
                except ssl.SSLCertVerificationError:
                    pass
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                connection.request("GET", "/.well-known/authn.json")
                if connection.getresponse().status != 400:
                    raise AssertionError(
                        "Plaintext application request reached the TLS listener"
                    )
            except (ConnectionError, http.client.RemoteDisconnected):
                pass
            finally:
                connection.close()
        with E2EKubernetesDeployer.port_forward(
            namespace, "service/" + service, http_port
        ) as port:
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                connection.request(
                    "POST",
                    "/auth/password/verify?transport=redirect",
                    body="probe",
                    headers={"Host": host},
                )
                response = connection.getresponse()
                from urllib.parse import urlsplit

                location = urlsplit(response.getheader("Location", ""))
                if (
                    response.status != 308
                    or location.scheme != "https"
                    or location.hostname != host
                    or location.path != "/auth/password/verify"
                    or location.query != "transport=redirect"
                ):
                    raise AssertionError(
                        "HTTP must issue a method-preserving HTTPS redirect with the original host, path and query"
                    )
            finally:
                connection.close()
