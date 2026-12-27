"""Local device identity and atomic, exact certificate pins."""

import hashlib
import json
import os
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from duet.core.tls import _publish_once

from .packets import DEVICE_ID, ProtocolError, clean_name


@dataclass(frozen=True, slots=True)
class DeviceCertificate:
    certificate: x509.Certificate
    device_id: str

    @property
    def fingerprint(self) -> bytes:
        return self.certificate.fingerprint(hashes.SHA256())

    @property
    def public_key(self) -> bytes:
        return self.certificate.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
        )


@dataclass(frozen=True, slots=True)
class LocalIdentity:
    device: DeviceCertificate
    key: rsa.RSAPrivateKey


def read_certificate(certificate: x509.Certificate) -> DeviceCertificate:
    names = certificate.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
    if len(names) != 1 or not DEVICE_ID.fullmatch(names[0].value):
        raise ProtocolError("Certificate has an invalid device ID")
    now = datetime.now(UTC)
    if not certificate.not_valid_before_utc <= now < certificate.not_valid_after_utc:
        raise ProtocolError("Certificate is outside its validity period")
    return DeviceCertificate(certificate, names[0].value)


def _generate_identity() -> bytes:
    device_id = uuid.uuid4().hex
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, device_id)])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=3650))
        .sign(key, hashes.SHA256())
    )
    return certificate.public_bytes(serialization.Encoding.PEM) + key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )


def load_identity(directory: Path) -> LocalIdentity:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / "identity.pem"
    if not path.exists():
        _publish_once(path, _generate_identity())
    if os.name != "nt":
        path.chmod(0o600)
    data = path.read_bytes()
    device = read_certificate(x509.load_pem_x509_certificate(data))
    key = serialization.load_pem_private_key(data, password=None)
    if not isinstance(key, rsa.RSAPrivateKey) or key.public_key() != (
        device.certificate.public_key()
    ):
        raise ProtocolError("Local Companion certificate and key differ")
    return LocalIdentity(device, key)


def verification_code(
    local: DeviceCertificate, peer: DeviceCertificate, timestamp: int
) -> str:
    keys = sorted((local.public_key, peer.public_key), reverse=True)
    return (
        hashlib.sha256(b"".join(keys) + str(timestamp).encode("ascii"))
        .hexdigest()[:8]
        .upper()
    )


class Pins:
    """Store each peer certificate independently of the browser-sharing trust root."""

    def __init__(self, directory: Path) -> None:
        self._directory = directory / "peers"

    def _path(self, device_id: str) -> Path:
        if not DEVICE_ID.fullmatch(device_id):
            raise ProtocolError("Invalid device ID")
        # Windows filesystems fold case. Hashing keeps IDs with differing case distinct.
        return self._directory / hashlib.sha256(device_id.encode("ascii")).hexdigest()

    def fingerprint(self, device_id: str) -> bytes | None:
        path = self._path(device_id)
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            return None
        certificate, _, _ = self._load(data)
        if (
            certificate.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value
            != device_id
        ):
            raise ProtocolError("Stored certificate and device ID differ")
        return certificate.fingerprint(hashes.SHA256())

    @staticmethod
    def _load(data: bytes) -> tuple[x509.Certificate, str, str]:
        record = json.loads(data)
        certificate = x509.load_pem_x509_certificate(
            record["certificate"].encode("ascii")
        )
        return certificate, clean_name(record["name"]), record["device_type"]

    def peers(self):
        if not self._directory.exists():
            return
        for path in self._directory.iterdir():
            if len(path.name) != 64 or any(
                char not in "0123456789abcdef" for char in path.name
            ):
                continue
            certificate, name, device_type = self._load(path.read_bytes())
            names = certificate.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
            if len(names) != 1 or path != self._path(names[0].value):
                raise ProtocolError("Stored certificate and device ID differ")
            yield names[0].value, name, device_type

    def remember(self, peer: DeviceCertificate, name: str, device_type: str) -> None:
        self._directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        record = {
            "certificate": peer.certificate.public_bytes(
                serialization.Encoding.PEM
            ).decode("ascii"),
            "name": name,
            "device_type": device_type,
        }
        _publish_once(self._path(peer.device_id), json.dumps(record).encode("utf-8"))
        if self.fingerprint(peer.device_id) != peer.fingerprint:
            raise ProtocolError("A different certificate is already pinned")

    def forget(self, device_id: str) -> None:
        self._path(device_id).unlink(missing_ok=True)
