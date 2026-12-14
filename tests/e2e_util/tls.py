"""Disposable Docker server identities with a private CA and verified client trust."""

from datetime import datetime, timedelta, timezone
import ipaddress
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID


class LocalPKI:
    def __init__(self, directory: Path, components: dict[str, list[str]]) -> None:
        self.directory = directory
        directory.mkdir(parents=True, exist_ok=True)
        directory.chmod(0o700)
        if all(
            (directory / component / filename).is_file()
            for component in components
            for filename in ("tls.crt", "tls.key", "ca.crt")
        ):
            valid_until = datetime.now(timezone.utc) + timedelta(hours=1)
            certificates = [
                x509.load_pem_x509_certificate(
                    (directory / component / "tls.crt").read_bytes()
                )
                for component in components
            ]
            if all(
                certificate.not_valid_after_utc > valid_until
                for certificate in certificates
            ):
                self.ca = (directory / next(iter(components)) / "ca.crt").read_bytes()
                return
        now = datetime.now(timezone.utc)
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        subject = x509.Name(
            [x509.NameAttribute(NameOID.COMMON_NAME, "Flowgent E2E CA")]
        )
        ca = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(subject)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=5))
            .not_valid_after(now + timedelta(days=3))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .sign(key, hashes.SHA256())
        )
        self.ca = ca.public_bytes(serialization.Encoding.PEM)
        for component, names in components.items():
            leaf_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            san = [x509.DNSName(name) for name in names]
            san.append(x509.IPAddress(ipaddress.ip_address("127.0.0.1")))
            leaf = (
                x509.CertificateBuilder()
                .subject_name(
                    x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, names[0])])
                )
                .issuer_name(subject)
                .public_key(leaf_key.public_key())
                .serial_number(x509.random_serial_number())
                .not_valid_before(now - timedelta(minutes=5))
                .not_valid_after(now + timedelta(days=2))
                .add_extension(x509.SubjectAlternativeName(san), critical=False)
                .add_extension(
                    x509.BasicConstraints(ca=False, path_length=None), critical=True
                )
                .add_extension(
                    x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]),
                    critical=False,
                )
                .sign(key, hashes.SHA256())
            )
            target = directory / component
            target.mkdir(mode=0o755, exist_ok=True)
            self.write(
                target / "tls.crt", leaf.public_bytes(serialization.Encoding.PEM)
            )
            self.write(
                target / "tls.key",
                leaf_key.private_bytes(
                    serialization.Encoding.PEM,
                    serialization.PrivateFormat.PKCS8,
                    serialization.NoEncryption(),
                ),
            )
            self.write(target / "ca.crt", self.ca)

    @staticmethod
    def write(path: Path, data: bytes) -> None:
        path.write_bytes(data)
        # The parent state directory is private on the host; each container mounts
        # only its own read-only identity, including non-root AuthGuard images.
        path.chmod(0o644)
