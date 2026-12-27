"""Seals bought readings for the buyer's key, so nobody on the way, a gateway included, can read them."""
import base64
import json

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from .documents import Refused
from .keys import Key


def _cipher(shared: bytes, once: str, to: str) -> AESGCM:
    return AESGCM(HKDF(hashes.SHA256(), 32, None, b"sensora/3/sealed" + bytes.fromhex(once + to)).derive(shared))


def seal(to: str, body: dict) -> dict:
    once = Key.new()  # used for this one answer, so the fixed nonce below is never used twice with one key
    box = _cipher(once.exchange(to), once.public, to).encrypt(bytes(12), json.dumps(body).encode(), None)
    return {"key": once.public, "box": base64.b64encode(box).decode()}


def unseal(key: Key, sealed: dict) -> dict:
    try:
        cipher = _cipher(key.exchange(sealed["key"]), sealed["key"], key.public)
        return json.loads(cipher.decrypt(bytes(12), base64.b64decode(sealed["box"]), None))
    except (InvalidTag, KeyError, TypeError, ValueError):
        raise Refused("the delivery could not be opened with the buyer's key") from None
