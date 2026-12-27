"""One byte form for every signed or hashed document, and the BSV address form."""
import hashlib
import json

_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def canonical(doc: dict) -> bytes:
    """Sorted keys, no spaces, UTF-8. Floats are refused: two languages can print the same float differently."""
    def check(value):
        if isinstance(value, float):
            raise ValueError("write a measured value as text, not as a float")
        if isinstance(value, dict):
            for key, item in value.items():
                if not isinstance(key, str):
                    raise ValueError("document keys must be text")
                check(item)
        elif isinstance(value, (list, tuple)):
            for item in value:
                check(item)
        elif not (value is None or isinstance(value, (str, int, bool))):
            raise ValueError(f"cannot write a {type(value).__name__}")
    check(doc)
    return json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def sha256(*parts: bytes) -> bytes:
    return hashlib.sha256(b"".join(parts)).digest()


def base58check(payload: bytes) -> str:
    data = payload + sha256(sha256(payload))[:4]
    number, text = int.from_bytes(data, "big"), ""
    while number:
        number, digit = divmod(number, 58)
        text = _B58[digit] + text
    return "1" * (len(data) - len(data.lstrip(b"\0"))) + text


def base58check_decode(text: str) -> bytes:
    number = 0
    for char in text:
        if char not in _B58:
            raise ValueError("not a base58 text")
        number = number * 58 + _B58.index(char)
    zeros = len(text) - len(text.lstrip("1"))
    data = b"\0" * zeros + number.to_bytes((number.bit_length() + 7) // 8, "big")
    if len(data) < 5 or sha256(sha256(data[:-4]))[:4] != data[-4:]:
        raise ValueError("the checksum does not match")
    return data[:-4]
