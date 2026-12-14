"""Identify the on-network runner from its mTLS leaf cert — SECURITY-SENSITIVE.

The runner's identity must come from something the CA sets, not from names the requester
supplies. The Subject CN and SAN contents of a step-ca leaf are not authoritative on their
own (for SCEP-issued certs they come from the device's request).

What the CA does set is step-ca's provisioner extension (OID 1.3.6.1.4.1.37476.9000.64.1):
written on every issuance, replacing any copy a template or request tried to supply, and
kept across ``step ca renew``. Its DER is::

    SEQUENCE { INTEGER type, OCTET STRING name, OCTET STRING credentialID, ... }

So the runner is authorized only when the leaf was issued by an allowlisted JWK
provisioner (type 1); SCEP certs (type 10) are refused. The host then comes from the
leaf's SPIFFE ID, which for these JWK certs is set by the operator who minted the token.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass
from urllib.parse import unquote

from cryptography import x509
from cryptography.x509.oid import ExtensionOID, ObjectIdentifier

STEP_PROVISIONER_OID = ObjectIdentifier("1.3.6.1.4.1.37476.9000.64.1")
STEP_TYPE_JWK = 1
STEP_TYPE_SCEP = 10
SPIFFE_HOST_PREFIX = "spiffe://relops.mozilla/host/"


class RunnerCertError(Exception):
    """The leaf can't identify a runner. The message is safe to return to the caller."""


@dataclass(frozen=True)
class RunnerCert:
    host: str
    provisioner_type: int
    provisioner_name: str


def load_leaf(header: str) -> x509.Certificate:
    """The LB forwards the leaf as base64 of a PEM (or DER) cert."""
    try:
        raw = base64.b64decode(header.strip().replace("\n", "").replace("\r", ""), validate=False)
    except Exception as e:
        raise RunnerCertError("client cert leaf is not valid base64") from e
    for load in (x509.load_pem_x509_certificate, x509.load_der_x509_certificate):
        try:
            return load(raw)
        except ValueError:
            continue
    raise RunnerCertError("client cert leaf is neither PEM nor DER")


def _tlv(buf: bytes, i: int) -> tuple[int, bytes, int]:
    """Read one definite-length DER TLV at buf[i]. Returns (tag, value, next_index)."""
    if i + 2 > len(buf):
        raise RunnerCertError("provisioner extension truncated")
    tag = buf[i]
    length = buf[i + 1]
    i += 2
    if length & 0x80:
        n = length & 0x7F
        if n == 0 or n > 4 or i + n > len(buf):
            raise RunnerCertError("provisioner extension has a bad length")
        length = int.from_bytes(buf[i : i + n], "big")
        i += n
    if i + length > len(buf):
        raise RunnerCertError("provisioner extension truncated")
    return tag, buf[i : i + length], i + length


def provisioner_of(cert: x509.Certificate) -> tuple[int, str]:
    """(type, name) from step-ca's provisioner extension."""
    try:
        der = cert.extensions.get_extension_for_oid(STEP_PROVISIONER_OID).value.value
    except x509.ExtensionNotFound as e:
        raise RunnerCertError("client cert has no step-ca provisioner extension") from e
    return provisioner_of_ext(der)


def provisioner_of_ext(der: bytes) -> tuple[int, str]:
    """(type, name) from the DER value of step-ca's provisioner extension."""
    tag, body, end = _tlv(der, 0)
    if tag != 0x30 or end != len(der):
        raise RunnerCertError("provisioner extension is not a SEQUENCE")
    tag, typ, i = _tlv(body, 0)
    if tag != 0x02 or not 0 < len(typ) <= 2:
        raise RunnerCertError("provisioner extension type is not a small INTEGER")
    tag, name, _ = _tlv(body, i)
    if tag != 0x04:
        raise RunnerCertError("provisioner extension name is not an OCTET STRING")
    return int.from_bytes(typ, "big"), name.decode("utf-8", "replace")


def spiffe_host(cert: x509.Certificate) -> str:
    """The single host named by the leaf's relops SPIFFE IDs, as a lowercase short name."""
    try:
        sans = cert.extensions.get_extension_for_oid(ExtensionOID.SUBJECT_ALTERNATIVE_NAME).value
    except x509.ExtensionNotFound as e:
        raise RunnerCertError("client cert has no SubjectAltName") from e
    hosts = set()
    for uri in sans.get_values_for_type(x509.UniformResourceIdentifier):
        uri = unquote(uri)
        if uri.startswith(SPIFFE_HOST_PREFIX):
            host = uri[len(SPIFFE_HOST_PREFIX):].split("/", 1)[0].split(".")[0].strip().lower()
            if host:
                hosts.add(host)
    if len(hosts) != 1:
        raise RunnerCertError(f"client cert must name exactly one SPIFFE host, found {len(hosts)}")
    return hosts.pop()


def identify(leaf_header: str, allowed_provisioners: list[str]) -> RunnerCert:
    """Parse and check the leaf. Raises RunnerCertError unless an allowlisted JWK
    provisioner issued it. The caller still checks the host against its allowlist."""
    if not leaf_header:
        raise RunnerCertError("client cert leaf was not forwarded")
    cert = load_leaf(leaf_header)
    typ, name = provisioner_of(cert)
    if typ != STEP_TYPE_JWK:
        raise RunnerCertError(f"client cert was issued by a type-{typ} provisioner, not JWK")
    if name not in allowed_provisioners:
        raise RunnerCertError(f"client cert provisioner '{name}' is not allowed to act as the runner")
    return RunnerCert(host=spiffe_host(cert), provisioner_type=typ, provisioner_name=name)
