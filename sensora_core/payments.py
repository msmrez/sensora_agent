"""Looks a payment up on the blockchain and reads what it pays. It never makes or sends one."""
import base64
import json
import re
import urllib.error
import urllib.request

from .encoding import base58check_decode, sha256

BITAILS_RAW = "https://api.bitails.io/download/tx/{}/hex"
BITAILS = "https://api.bitails.io/tx/{}"
JUNGLEBUS = "https://junglebus.gorillapool.io/v1/transaction/get/{}"


class Unreachable(Exception):
    """No service could be asked, so nothing is known about the payment."""


def _ask(url: str) -> bytes | None:
    """The answer, or None when the service says it has no such transaction."""
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "sensora"}), timeout=15) as answer:
            return answer.read(2_000_000)
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None
        raise


def look_up(txid: str, ask=_ask) -> tuple[bytes | None, int | bool]:
    """(the raw transaction or None, the time of its block, or True or False when only that is known). Two services are asked; the raw data must hash to the
    transaction's id, so neither can invent a payment."""
    if not re.fullmatch(r"[0-9a-f]{64}", txid):
        raise ValueError("a transaction id is 64 small hex digits")
    raw, mined, failed = None, False, 0
    try:
        found = ask(JUNGLEBUS.format(txid))
        if found:
            data = json.loads(found)
            raw = _genuine(base64.b64decode(data["transaction"]), txid)
            mined = raw is not None and _block(data.get("block_height"), data.get("block_time"))
    except (OSError, ValueError, KeyError, TypeError):
        failed += 1
    if raw is None or not mined:
        try:
            text = ask(BITAILS_RAW.format(txid)) if raw is None else None
            raw = raw or (_genuine(bytes.fromhex(text.decode().strip()), txid) if text else None)
            status = ask(BITAILS.format(txid)) if raw else None
            if not mined and status:
                data = json.loads(status)
                mined = _block(data.get("blockheight"), data.get("blocktime"))
        except (OSError, ValueError, AttributeError):
            failed += 1
    if raw is None and failed:
        raise Unreachable
    return raw, mined


def _block(height, time) -> int | bool:
    return (time if type(time) is int and time > 0 else True) if height else False


def _genuine(raw: bytes, txid: str) -> bytes | None:
    return raw if sha256(sha256(raw))[::-1].hex() == txid else None


def pay_script(address: str) -> bytes:
    data = base58check_decode(address)
    if len(data) != 21 or data[0] != 0:
        raise ValueError("not a BSV address")
    return b"\x76\xa9\x14" + data[1:] + b"\x88\xac"


def _number(raw: bytes, at: int) -> tuple[int, int]:
    first = raw[at]
    if first < 0xFD:
        return first, at + 1
    size = {0xFD: 2, 0xFE: 4, 0xFF: 8}[first]
    return int.from_bytes(raw[at + 1:at + 1 + size], "little"), at + 1 + size


def outputs(raw: bytes) -> list[tuple[int, bytes]]:
    """[(satoshis, script)]"""
    count, at = _number(raw, 4)
    for _ in range(count):
        size, at = _number(raw, at + 36)
        at += size + 4
    count, at = _number(raw, at)
    found = []
    for _ in range(count):
        sats = int.from_bytes(raw[at:at + 8], "little")
        size, at = _number(raw, at + 8)
        found.append((sats, raw[at:at + size]))
        at += size
    return found


def memo_script(memo: str) -> bytes:
    """OP_FALSE OP_RETURN <memo>. Our memo is 73 bytes, so its length is a single byte."""
    data = memo.encode()
    if not 0 < len(data) <= 75:
        raise ValueError("the memo is too long")
    return b"\x00\x6a" + bytes([len(data)]) + data


MEMO = "sensora3:"


def pays(raw: bytes, address: str, sats: int, memo: str) -> bool:
    """Whether the transaction pays for this memo and for no other: one output must not count for two orders."""
    try:
        found = outputs(raw)
    except IndexError:
        return False
    script, note, start = pay_script(address), memo_script(memo), memo_script(memo)[:3] + MEMO.encode()
    memos = [s for _, s in found if s.startswith((start, start[1:]))]
    return len(memos) == 1 and memos[0] in (note, note[1:]) and any(s == script and v >= sats for v, s in found)
