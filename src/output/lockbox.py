"""Lock page data so only the owner's bookmark link can read it.

The repo and its GitHub Pages site are public. The build seals the page's
data to a public key kept in the repo (data/options_pubkey.txt); the
matching private key exists only in the owner's bookmark, after the '#' of
the page address, which browsers never send to the server. So no GitHub
secret, login or password is involved, and nothing in the repo or on the
site can open the data.

Scheme (all standard, and all in the browser's built-in WebCrypto):
  ephemeral ECDH P-256 key per build -> shared secret with the owner's key
  -> HKDF-SHA256 (random salt) -> AES-256-GCM over the gzipped JSON.
"""
from __future__ import annotations

import base64
import gzip
import json
import os

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

INFO = b"stock-mon page lock v1"


def b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def unb64u(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def new_keypair() -> tuple[str, str]:
    """(public key for the repo, private key for the bookmark), base64url:
    the public key as an uncompressed point, the private key as its 32-byte
    scalar (43 characters in the link)."""
    priv = ec.generate_private_key(ec.SECP256R1())
    d = priv.private_numbers().private_value.to_bytes(32, "big")
    return b64u(_raw_pub(priv.public_key())), b64u(d)


def _raw_pub(pub: ec.EllipticCurvePublicKey) -> bytes:
    return pub.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)


def _aes_key(shared: bytes, salt: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=salt, info=INFO).derive(shared)


def seal(obj, pub_b64u: str) -> dict:
    """JSON-able obj -> {"v", "pub", "epk", "salt", "iv", "ct"} (all text)."""
    owner = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), unb64u(pub_b64u))
    eph = ec.generate_private_key(ec.SECP256R1())
    salt, iv = os.urandom(16), os.urandom(12)
    key = _aes_key(eph.exchange(ec.ECDH(), owner), salt)
    plain = gzip.compress(json.dumps(obj, separators=(",", ":")).encode(), mtime=0)
    return {"v": 1, "pub": pub_b64u, "epk": b64u(_raw_pub(eph.public_key())),
            "salt": b64u(salt), "iv": b64u(iv),
            "ct": base64.b64encode(AESGCM(key).encrypt(iv, plain, None)).decode()}


def open_box(box: dict, priv_b64u: str):
    """The inverse of seal(), for tests and for checking a live page."""
    d = int.from_bytes(unb64u(priv_b64u), "big")
    priv = ec.derive_private_key(d, ec.SECP256R1())
    epk = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), unb64u(box["epk"]))
    key = _aes_key(priv.exchange(ec.ECDH(), epk), unb64u(box["salt"]))
    plain = AESGCM(key).decrypt(unb64u(box["iv"]), base64.b64decode(box["ct"]), None)
    return json.loads(gzip.decompress(plain))
