"""require_runner must authorize on step-ca's provisioner extension, never on CN or SANs alone."""
from __future__ import annotations

import base64
import datetime as dt

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from fastapi import HTTPException

from app import runner_cert
from app.api import reprovision
from app.config import settings

RUNNER = "macmini-m4-81"
ADMIN = "admin@mozilla.com"
# The provisioner extension value from the live runner leaf on macmini-m4-81 (2026-12-14):
# SEQUENCE { INTEGER 1 (JWK), OCTET STRING "admin@mozilla.com", OCTET STRING <key id> }.
LIVE_RUNNER_EXT = bytes.fromhex(
    "3043020101041161646d696e406d6f7a696c6c612e636f6d042b4b7132414e6d4333706a54794a76474e5938"
    "6f68506f75447a4b724f584f48364f715f4e464c7759675777"
)
_KEY = ec.generate_private_key(ec.SECP256R1())


def _der_len(n: int) -> bytes:
    return bytes([n]) if n < 0x80 else bytes([0x81, n])


def prov_ext(typ: int, name: str) -> bytes:
    body = b"\x02\x01" + bytes([typ])
    body += b"\x04" + _der_len(len(name)) + name.encode()
    body += b"\x04\x00"
    return b"\x30" + _der_len(len(body)) + body


def leaf(cn: str = RUNNER, uris: list[str] | None = None, ext: bytes | None = None) -> str:
    """A leaf as the LB forwards it: base64 of the PEM."""
    if uris is None:
        uris = [f"spiffe://relops.mozilla/host/{RUNNER}/role/gecko_t_osx_1500_m4_no_sip"]
    now = dt.datetime.now(dt.UTC)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])
    b = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(_KEY.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(now + dt.timedelta(hours=1))
    )
    if uris:
        b = b.add_extension(
            x509.SubjectAlternativeName([x509.UniformResourceIdentifier(u) for u in uris]), False
        )
    if ext is not None:
        b = b.add_extension(x509.UnrecognizedExtension(runner_cert.STEP_PROVISIONER_OID, ext), False)
    pem = b.sign(_KEY, hashes.SHA256()).public_bytes(serialization.Encoding.PEM)
    return base64.b64encode(pem).decode()


@pytest.fixture(autouse=True)
def runner_settings(monkeypatch):
    monkeypatch.setattr(settings, "reprovision_runner_hosts", RUNNER)
    monkeypatch.setattr(settings, "reprovision_runner_provisioners", ADMIN)
    monkeypatch.setattr(settings, "reprovision_runner_token", "")


def call(leaf_header: str, verified: str = "true", token: str = "") -> str:
    return reprovision.require_runner(
        x_reprovision_runner_token=token,
        x_client_cert_chain_verified=verified,
        x_client_cert_leaf=leaf_header,
    )


def denied(leaf_header: str, verified: str = "true", token: str = "") -> int:
    with pytest.raises(HTTPException) as e:
        call(leaf_header, verified, token)
    return e.value.status_code


def test_live_runner_extension_parses():
    assert runner_cert.provisioner_of_ext(LIVE_RUNNER_EXT) == (1, ADMIN)


def test_live_runner_cert_shape_is_accepted():
    assert call(leaf(ext=LIVE_RUNNER_EXT)) == f"cert:{RUNNER}"


def test_scep_cert_naming_the_runner_is_refused():
    assert denied(leaf(ext=prov_ext(runner_cert.STEP_TYPE_SCEP, "scep-no-sip"))) == 403


def test_cert_without_provisioner_extension_is_refused():
    assert denied(leaf(ext=None)) == 403


def test_jwk_cert_from_other_provisioner_is_refused():
    # The tart hosts' renewing certs are JWK too, but from jwk-tart-* provisioners.
    assert denied(leaf(ext=prov_ext(1, "jwk-tart-gecko-t-osx-1500-m-vms"))) == 403


def test_cn_is_ignored():
    # A runner-named CN with no runner SPIFFE does not authenticate...
    assert denied(leaf(cn=RUNNER, uris=[], ext=prov_ext(1, ADMIN))) == 403
    # ...and a mismatched CN doesn't matter when the SPIFFE host is right.
    assert call(leaf(cn="Mac mini", ext=prov_ext(1, ADMIN))) == f"cert:{RUNNER}"


def test_two_spiffe_hosts_are_refused():
    uris = [
        "spiffe://relops.mozilla/host/macmini-m4-99/role/x",
        f"spiffe://relops.mozilla/host/{RUNNER}/role/x",
    ]
    assert denied(leaf(uris=uris, ext=prov_ext(1, ADMIN))) == 403


def test_host_not_allowlisted_is_refused():
    uris = ["spiffe://relops.mozilla/host/macmini-m4-99/role/x"]
    assert denied(leaf(uris=uris, ext=prov_ext(1, ADMIN))) == 403


def test_verified_but_no_leaf_is_refused():
    assert denied("") == 403


def test_garbage_leaf_is_refused():
    assert denied("not-a-cert") == 403
    assert denied(base64.b64encode(b"\x30\x03\x02\x01\x01").decode()) == 403


def test_truncated_extension_is_refused():
    assert denied(leaf(ext=prov_ext(1, ADMIN)[:-4])) == 403


def test_rejected_cert_never_falls_back_to_token(monkeypatch):
    monkeypatch.setattr(settings, "reprovision_runner_token", "s3cret")
    assert denied(leaf(ext=prov_ext(10, "scep-no-sip")), token="s3cret") == 403


def test_unverified_chain_ignores_leaf(monkeypatch):
    # The human backend sends an empty Chain-Verified; a forged Leaf must not count.
    assert denied(leaf(ext=prov_ext(1, ADMIN)), verified="") == 401
    monkeypatch.setattr(settings, "reprovision_runner_token", "s3cret")
    assert call("", verified="", token="s3cret") == "token"


def test_disabled_without_allowlist_or_token(monkeypatch):
    monkeypatch.setattr(settings, "reprovision_runner_hosts", "")
    assert denied(leaf(ext=prov_ext(1, ADMIN))) == 503
