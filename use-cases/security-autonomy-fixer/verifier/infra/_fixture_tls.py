"""Create private, short-lived TLS identities for the Compose E2E network."""

from datetime import datetime, timedelta, timezone
from ipaddress import ip_address
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID


def create_tls_directory(directory: Path, gateway_host: str) -> Path:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory.chmod(0o700)
    now = datetime.now(timezone.utc)
    authority = x509.Name(
        [x509.NameAttribute(NameOID.COMMON_NAME, "Flowgent Compose E2E CA")]
    )
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def certificate(name, key):
        return (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(authority)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=1))
            .not_valid_after(now + timedelta(days=1))
        )

    ca = (
        certificate(authority, ca_key)
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), True)
        .sign(ca_key, hashes.SHA256())
    )
    ca_path = directory / "ca.crt"
    ca_path.write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    for service in (
        "envoy",
        "authguard-authn",
        "authguard-authz",
        "authguard-web",
        "mock-github",
        "flowgent",
        "web",
    ):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, service)])
        dns = [x509.DNSName(service)]
        if service == "envoy":
            dns.append(x509.DNSName(gateway_host))
        leaf = (
            certificate(name, key)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), True)
            .add_extension(
                x509.SubjectAlternativeName(
                    [*dns, x509.IPAddress(ip_address("127.0.0.1"))]
                ),
                False,
            )
            .add_extension(
                x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), False
            )
            .sign(ca_key, hashes.SHA256())
        )
        target = directory / service
        target.mkdir(exist_ok=True)
        (target / "tls.crt").write_bytes(leaf.public_bytes(serialization.Encoding.PEM))
        (target / "tls.key").write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
    return ca_path
