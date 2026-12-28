"""secp256k1 keys (the BSV curve). The same class serves the sensor's key and the seller's wallet key."""
import hashlib
import os
import re
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils

from .encoding import base58check, base58check_decode, canonical, sha256

ORDER = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
_ECDSA = ec.ECDSA(hashes.SHA256())


def _public(public_hex: str) -> ec.EllipticCurvePublicKey:
    if not re.fullmatch(r"0[23][0-9a-f]{64}", public_hex):  # one way to write a key, so two texts are never one key
        raise ValueError("expected a compressed public key (66 small hex digits)")
    return ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256K1(), bytes.fromhex(public_hex))


def public_der(public_hex: str) -> bytes:
    """The SubjectPublicKeyInfo form that RFC 3972 hashes (point uncompressed)."""
    return _public(public_hex).public_bytes(serialization.Encoding.DER,
                                            serialization.PublicFormat.SubjectPublicKeyInfo)


def bsv_address(public_hex: str) -> str:
    return base58check(b"\0" + hashlib.new("ripemd160", sha256(bytes.fromhex(public_hex))).digest())


def _message(kind: str, doc: dict) -> bytes:
    # The kind is part of what is signed, so a signature on an advert can never pass as one on a statement.
    return f"sensora/3/{kind}\n".encode() + canonical(doc)


class Key:
    def __init__(self, private: ec.EllipticCurvePrivateKey):
        self._private = private
        self.public = private.public_key().public_bytes(serialization.Encoding.X962,
                                                        serialization.PublicFormat.CompressedPoint).hex()

    @classmethod
    def new(cls) -> "Key":
        return cls(ec.generate_private_key(ec.SECP256K1()))

    @classmethod
    def from_hex(cls, text: str) -> "Key":
        return cls(ec.derive_private_key(int(text, 16), ec.SECP256K1()))

    @classmethod
    def from_wif(cls, wif: str) -> "Key":
        data = base58check_decode(wif.strip())
        if data[0] != 0x80 or not (len(data) == 33 or (len(data) == 34 and data[33] == 1)):
            raise ValueError("not a BSV private key (WIF)")
        return cls.from_hex(data[1:33].hex())

    @classmethod
    def load_or_create(cls, path: str | Path) -> "Key":
        """The sensor's own key: made on the first run, readable by its owner only, never sent anywhere."""
        path = Path(path)
        try:
            handle = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            return cls.from_hex(path.read_text().strip())
        key = cls.new()
        with os.fdopen(handle, "w") as file:
            file.write(f"{key._private.private_numbers().private_value:064x}\n")
            file.flush()
            os.fsync(file.fileno())  # an address must not be used while its key could still be lost in a power cut
        return key

    def sign(self, kind: str, doc: dict) -> str:
        r, s = utils.decode_dss_signature(self._private.sign(_message(kind, doc), _ECDSA))
        return utils.encode_dss_signature(r, min(s, ORDER - s)).hex()  # low s, as BSV libraries expect

    def exchange(self, public_hex: str) -> bytes:
        return self._private.exchange(ec.ECDH(), _public(public_hex))


def verify(public_hex: str, kind: str, doc: dict, signature: str) -> bool:
    try:
        if not re.fullmatch(r"([0-9a-f]{2})+", signature):  # one way to write a signature too
            return False
        r, s = utils.decode_dss_signature(bytes.fromhex(signature))
        if s > ORDER // 2 or utils.encode_dss_signature(r, s).hex() != signature:
            return False  # anyone can turn a signature into a second one that also fits; only the form we make counts
        _public(public_hex).verify(bytes.fromhex(signature), _message(kind, doc), _ECDSA)
        return True
    except (InvalidSignature, ValueError, TypeError):
        return False
