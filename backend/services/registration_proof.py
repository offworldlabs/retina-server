"""The signature a node may put on its registration, made with its device key.

Two request headers carry it: Retina-Node-Timestamp, when it was signed in Unix
seconds, and Retina-Node-Signature, `v1=` and the signature in base64. What is
signed is four lines of ASCII joined by a line feed, with none at the end:

    retina-node-registration-v1
    <node_id>
    <the timestamp header, as sent>
    <SHA-256 of the request body's bytes, lowercase hex>

It is verified against the public key the server holds for the node, and the
type of that key alone says how: Ed25519, ECDSA P-256 with SHA-256 in DER, or
RSA of 2048 to 4096 bits with PKCS#1 v1.5 and SHA-256. The contract publishes
the same rules to node authors (routes/node_register.py).

NODE_REGISTER_PROOF_WINDOW_S, 600 by default (60 to 86400), is how far the
timestamp may be from the server's clock. It is read at every call, and a value
that is not usable is the default, with a warning.

Public:

- TIMESTAMP_HEADER, SIGNATURE_HEADER: the two headers' names.
- window_s(): the setting, in seconds.
- ProofRejected: headers are there and do not verify. Its text is the reason,
  for the log, and never holds the key or what a header said.
- verify(headers, body, node_id, public_key, now): the fingerprint of the key
  that signed, or None for a request with neither header.
- fingerprint(public_key): the fingerprint verify would give for a signature with
  that key, or None when none could verify with it.
"""

import base64
import hashlib
import re
from datetime import datetime

from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, padding, rsa
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat, load_pem_public_key
from starlette.datastructures import Headers

from services.reregistration import setting

__all__ = ["SIGNATURE_HEADER", "TIMESTAMP_HEADER", "ProofRejected", "fingerprint", "verify", "window_s"]

TIMESTAMP_HEADER = "Retina-Node-Timestamp"
SIGNATURE_HEADER = "Retina-Node-Signature"

# The first line of the signed text, and what the signature header starts with.
_TEXT_VERSION = "retina-node-registration-v1"
_SIGNATURE_VERSION = "v1="

# Room for an RSA-4096 signature, the longest there is, which takes 687.
_MAX_HEADER_CHARS = 1024

# [0-9] rather than \d, which matches the digits of every script.
_TIMESTAMP = re.compile(r"[0-9]{1,12}")

# The types a signature is accepted from; _load narrows them by curve and size.
type _UsableKey = ed25519.Ed25519PublicKey | ec.EllipticCurvePublicKey | rsa.RSAPublicKey


class ProofRejected(Exception):
    """The request carries a signature, or part of one, that does not verify."""


def window_s() -> int:
    """How far a signature's timestamp may be from the server's clock, either way."""
    return setting("NODE_REGISTER_PROOF_WINDOW_S", "600", int, lambda v: 60 <= v <= 86400)


def _only_value(headers: Headers, name: str) -> str:
    values = headers.getlist(name)
    if len(values) != 1:
        raise ProofRejected(f"{len(values)} {name} headers instead of one")
    if not 0 < len(values[0]) <= _MAX_HEADER_CHARS:
        raise ProofRejected(f"{name} is empty or too long")
    return values[0]


def _load(public_key: str | None) -> _UsableKey:
    """The key held for a node, from its PEM. ProofRejected when there is none, or
    none a signature is accepted from."""
    if public_key is None:
        raise ProofRejected("no key is held for the node")
    try:
        key = load_pem_public_key(public_key.encode())
    except (ValueError, UnsupportedAlgorithm) as exc:
        raise ProofRejected("the key held for the node cannot be read") from exc
    if (
        isinstance(key, ed25519.Ed25519PublicKey)
        or (isinstance(key, ec.EllipticCurvePublicKey) and isinstance(key.curve, ec.SECP256R1))
        or (isinstance(key, rsa.RSAPublicKey) and 2048 <= key.key_size <= 4096)
    ):
        return key
    raise ProofRejected("the key held for the node is of a type or size that is not supported")


def _check(key: _UsableKey, signature: bytes, text: bytes) -> None:
    """Verify by the key's own type, which nothing in the request can choose."""
    if isinstance(key, ed25519.Ed25519PublicKey):
        key.verify(signature, text)
    elif isinstance(key, ec.EllipticCurvePublicKey):
        key.verify(signature, text, ec.ECDSA(hashes.SHA256()))
    else:
        key.verify(signature, text, padding.PKCS1v15(), hashes.SHA256())


def _fingerprint(key: _UsableKey) -> str:
    return hashlib.sha256(key.public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)).hexdigest()


def fingerprint(public_key: str | None) -> str | None:
    """The fingerprint verify gives for a signature made with `public_key`, a PEM,
    or None when no signature could verify with it: there is no key, or it
    cannot be read or is of a type or size that is not supported."""
    try:
        return _fingerprint(_load(public_key))
    except ProofRejected:
        return None


def verify(headers: Headers, body: bytes, node_id: str, public_key: str | None, now: datetime) -> str | None:
    """The fingerprint of the key that signed this registration, or None when
    it carries neither header. Anything else raises ProofRejected.

    `body` is the request's body as received, `public_key` the PEM held for the
    node, and `now` an aware datetime. The fingerprint is the SHA-256 of the
    key's DER SubjectPublicKeyInfo, in lowercase hex.
    """
    if not headers.getlist(TIMESTAMP_HEADER) and not headers.getlist(SIGNATURE_HEADER):
        return None

    timestamp = _only_value(headers, TIMESTAMP_HEADER)
    encoded = _only_value(headers, SIGNATURE_HEADER)
    if not _TIMESTAMP.fullmatch(timestamp):
        raise ProofRejected(f"{TIMESTAMP_HEADER} is not 1 to 12 digits")
    window = window_s()
    if abs(now.timestamp() - int(timestamp)) > window:
        raise ProofRejected(f"{TIMESTAMP_HEADER} is more than {window} s from the server's clock")
    if not encoded.startswith(_SIGNATURE_VERSION):
        raise ProofRejected(f"{SIGNATURE_HEADER} is of an unknown version")
    try:
        # validate=True: without it, characters outside the alphabet are dropped.
        signature = base64.b64decode(encoded.removeprefix(_SIGNATURE_VERSION), validate=True)
    except ValueError as exc:
        raise ProofRejected(f"{SIGNATURE_HEADER} is not base64") from exc

    key = _load(public_key)
    try:
        text = "\n".join((_TEXT_VERSION, node_id, timestamp, hashlib.sha256(body).hexdigest())).encode("ascii")
        _check(key, signature, text)
    except (InvalidSignature, UnicodeEncodeError) as exc:
        raise ProofRejected("the signature does not verify with the key held for the node") from exc
    return _fingerprint(key)
