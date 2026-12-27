"""Checks a Timestamped receipt: that an hour's fingerprint is recorded on the BSV blockchain.

`check` works offline and asks nobody. `on_chain` then looks the transaction up. It checks that the transaction carries the
receipt's hash; the full check of Timestamped's own format, with the block itself, is in Timestamped's open verifier.
"""
from . import payments
from .documents import Refused
from .encoding import sha256
from .proof import root_from_path

IN_BLOCK, SEEN, MISSING, UNKNOWN = "in a block", "on the network, not in a block yet", "not recorded", "could not be looked up"
LATE = "in a block, but more than a day after the hour"  # a history made up later would look like this
IN_TIME = 86400  # seconds


def _32(text: str | None) -> bytes:
    data = bytes(32) if text is None else bytes.fromhex(text)
    if len(data) != 32:
        raise ValueError("expected 32 bytes")
    return data


def digest(record: dict) -> str:
    stream = (record.get("stream_id") or "").encode()
    if len(stream) > 64 or record.get("nonce") is None:
        raise ValueError("the record is not in the right form")
    return sha256(b"timestamped.io/record1.0", _32(record["nonce"]), _32(record["file_hash"]),
                  _32(record.get("metadata_commitment")), bytes([len(stream)]), stream,
                  (record.get("sequence") or 0).to_bytes(8, "big"), _32(record.get("prev_digest"))).hex()


def check(receipt: dict, fingerprint: str) -> tuple[str, str]:
    """(transaction id, the hash that transaction must carry), if the receipt is about this fingerprint."""
    try:
        if receipt["format"] != "timestamped.io/receipt" or receipt["version"] != "1.0":
            raise ValueError("unknown format")
        record, anchor = receipt["record"], receipt["anchor"]
        if record["file_hash"].lower() != fingerprint:
            raise Refused("the receipt is about something else")
        top = digest(record)
        if top != receipt["digest"]:
            raise ValueError("the record does not match its digest")
        if anchor["method"] == "merkle":
            tree = anchor["merkle"]
            top = root_from_path(sha256(b"\0", bytes.fromhex(top)), tree["index"], tree["size"], tree["path"]).hex()
            if top != tree["root"]:
                raise ValueError("the batch does not match its root")
        elif anchor["method"] != "single":
            raise ValueError("unknown method")
        if not isinstance(anchor["txid"], str):
            raise ValueError("no transaction yet")
        return anchor["txid"], top
    except Refused:
        raise
    except (AttributeError, KeyError, OverflowError, RecursionError, TypeError, ValueError) as reason:
        raise Refused(f"the receipt is not good: {reason}") from None


def on_chain(receipt: dict | None, fingerprint: str, look_up=payments.look_up, start: int | None = None) -> str:
    """`start` is the hour's: with it, a record that was made long after the hour is told apart."""
    if receipt is None:
        return MISSING
    txid, top = check(receipt, fingerprint)
    try:
        raw, mined = look_up(txid)
    except payments.Unreachable:
        return UNKNOWN
    except ValueError:
        return MISSING
    if raw is None:
        return MISSING
    try:
        carries = any(script[:1] == b"\x6a" or script[:2] == b"\x00\x6a" for _, script in payments.outputs(raw)
                      if bytes.fromhex(top) in script)
    except IndexError:
        carries = False
    if not carries:
        raise Refused("the transaction in the receipt does not carry this hour's hash")
    if start is not None and type(mined) is int and mined > start + 3600 + IN_TIME:
        return LATE
    return IN_BLOCK if mined else SEEN
