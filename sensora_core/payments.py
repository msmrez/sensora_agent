"""Looks a payment up on the blockchain and reads what it pays. It never makes or sends one."""
import base64
import http.client
import json
import re
import socket
import threading
import time as clock
import urllib.parse

from .encoding import base58check_decode, sha256

BITAILS_RAW = "https://api.bitails.io/download/tx/{}/hex"
BITAILS = "https://api.bitails.io/tx/{}"
JUNGLEBUS = "https://junglebus.gorillapool.io/v1/transaction/get/{}"
BITAILS_ADDRESS = "https://api.bitails.io/address/{}/history?limit=500"
WHATSONCHAIN_ADDRESS = "https://api.whatsonchain.com/v1/bsv/main/address/{}/{}/history"


MOST_SECONDS = 10  # for one answer, from start to end
BROKEN = (OSError, ValueError, KeyError, TypeError, AttributeError, http.client.HTTPException)


class Unreachable(Exception):
    """No service could be asked, so nothing is known about the payment."""


def _ask(url: str) -> bytes | None:
    """The answer, or None when the service says it has no such transaction."""
    status, text = talk(url)
    if status == 404:
        return None
    if status != 200:
        raise OSError(f"the service answered {status}")
    return text


def talk(url: str, body: dict | None = None) -> tuple[int, bytes]:
    """(status, answer) to a GET, or to a POST of `body`. A watchdog cuts the connection, so a service that drips its answer
    can't hold anyone up."""
    parts = urllib.parse.urlsplit(url)
    connection = (http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection)(parts.hostname, parts.port, timeout=8)
    late = threading.Event()

    def cut() -> None:
        late.set()
        try:
            wire.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
    try:
        connection.connect()
        wire = connection.sock
        watchdog = threading.Timer(MOST_SECONDS, cut)
        watchdog.daemon = True
        watchdog.start()
        try:
            connection.request("GET" if body is None else "POST", parts.path + (f"?{parts.query}" if parts.query else ""),
                               None if body is None else json.dumps(body).encode(),
                               {"User-Agent": "sensora", **({} if body is None else {"Content-Type": "application/json"})})
            answer = connection.getresponse()
            text = answer.read(2_000_000)
        finally:
            watchdog.cancel()
    finally:
        connection.close()
    if late.is_set():
        raise TimeoutError
    return answer.status, text


def look_up(txid: str, ask=_ask) -> tuple[bytes | None, int | bool]:
    """(the raw transaction or None, the time of its block, or True or False when only that is known). Two services are asked. The raw data must hash to the
    transaction's id, so neither can change a payment. A service could still show one that the network never took, which is why
    a large payment must be in a block first."""
    if not re.fullmatch(r"[0-9a-f]{64}", txid):
        raise ValueError("a transaction id is 64 small hex digits")
    raw, mined, failed = None, False, 0
    try:
        found = ask(JUNGLEBUS.format(txid))
        if found:
            data = json.loads(found)
            raw = _genuine(base64.b64decode(data["transaction"]), txid)
            mined = raw is not None and _block(data.get("block_height"), data.get("block_time"))
    except BROKEN:
        failed += 1
    if raw is None or not mined:
        try:
            text = ask(BITAILS_RAW.format(txid)) if raw is None else None
            raw = raw or (_genuine(bytes.fromhex(text.decode().strip()), txid) if text else None)
            status = ask(BITAILS.format(txid)) if raw else None
            if not mined and status:
                data = json.loads(status)
                mined = _block(data.get("blockheight"), data.get("blocktime"))
        except BROKEN:
            failed += 1
    if raw is None and failed:
        raise Unreachable
    return raw, mined


def recent(address: str, ask=_ask, wait: float = 6) -> dict[str, int | None]:
    """{the id of a recent transaction at an address: what one service says it paid there, or None}, those not yet in a block
    too. These are only hints: what each one pays is read from the transaction itself, by look_up. All services are asked at
    once, and one that is slower than `wait` seconds is left out this time."""
    pay_script(address)  # refuses anything that is not an address
    answers: list[dict] = [None, None, None]

    def one(place: int, url: str, items: str, name: str) -> None:
        try:
            answer = ask(url)
            listed = json.loads(answer)[items] or [] if answer else []
            answers[place] = {item[name]: item.get("outputSatoshis") if type(item.get("outputSatoshis")) is int else None
                              for item in listed[:1000] if re.fullmatch(r"[0-9a-f]{64}", item[name])}
        except BROKEN:
            pass
    asked = [threading.Thread(target=one, args=(place, *what), daemon=True) for place, what in enumerate((
        (BITAILS_ADDRESS.format(address), "history", "txid"),
        (WHATSONCHAIN_ADDRESS.format(address, "unconfirmed"), "result", "tx_hash"),
        (WHATSONCHAIN_ADDRESS.format(address, "confirmed"), "result", "tx_hash")))]
    for thread in asked:
        thread.start()
    end = clock.monotonic() + wait
    for thread in asked:
        thread.join(max(0, end - clock.monotonic()))
    found = {}
    for answer in list(answers):
        for txid, sats in (answer or {}).items():
            found[txid] = found.get(txid) or sats
    if answers[0] is None and None in answers[1:]:
        raise Unreachable  # half a list would make older payments look new
    return found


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


def _memos(found: list[tuple[int, bytes]]) -> list[bytes]:
    start = memo_script(MEMO)[:2] + bytes([len(MEMO) + 64]) + MEMO.encode()
    return [s for _, s in found if s.startswith((start, start[1:]))]


def _ends_channel(raw: bytes) -> bool:
    """Whether it has the form of a channel's closing payment: one input, unlocked by two signatures (see channel.py)."""
    count, at = _number(raw, 4)
    size, at = _number(raw, at + 36)
    unlock = raw[at:at + size]
    return count == 1 and unlock[:1] == b"\x00" and len(unlock) > 2 and len(unlock) == 3 + unlock[1] + unlock[min(2 + unlock[1], size - 1)]


def plain_sums(raw: bytes, address: str) -> set[int]:
    """What a transaction without a Sensora memo pays to the address, output by output. A channel's closing payment has paid
    for its readings already, so it pays for no order."""
    try:
        found = outputs(raw)
        ended = _ends_channel(raw)
    except IndexError:
        return set()
    return set() if ended or _memos(found) else {sats for sats, script in found if script == pay_script(address)}


def pays(raw: bytes, address: str, sats: int, memo: str) -> bool:
    """Whether the transaction pays for this memo and for no other: one output must not count for two orders."""
    try:
        found = outputs(raw)
    except IndexError:
        return False
    script, note, memos = pay_script(address), memo_script(memo), _memos(found)
    return len(memos) == 1 and memos[0] in (note, note[1:]) and any(s == script and v >= sats for v, s in found)
