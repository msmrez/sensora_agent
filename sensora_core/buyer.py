"""What a buyer, a person's app or an AI agent, tests before paying."""
import http.client
import io
import ipaddress
import json
import os
import random
import socket
import threading
import time
import urllib.error
import urllib.parse

from . import documents, payments, proof, receipts
from .documents import Refused, reads_strangers


LARGEST_ANSWER, LARGEST_DELIVERY = 5_000_000, 25_000_000  # bytes


def _load(url: str, seconds: float, body: dict | None = None, most: int | None = None) -> dict:
    """The JSON answer to a GET, or to a POST of `body`.

    The deadline holds for everything, headers included: a watchdog cuts the connection, so nobody keeps a caller busy by
    dripping data. Redirects are errors: a sensor must answer itself, not send a caller to an address in their own network.
    """
    parts = urllib.parse.urlsplit(url)
    most = most or (LARGEST_DELIVERY if parts.path.endswith("/v3/readings") else LARGEST_ANSWER)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("not a web address")
    kind = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    connection, late = kind(parts.hostname, parts.port, timeout=min(seconds, 15)), threading.Event()

    def cut():
        late.set()
        try:
            wire.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    try:
        connection.connect()
        wire = connection.sock
        watchdog = threading.Timer(seconds, cut)
        watchdog.daemon = True
        watchdog.start()
        try:
            data = None if body is None else json.dumps(body).encode()
            path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
            connection.request("GET" if data is None else "POST", path, data, {"Content-Type": "application/json", "User-Agent": "sensora"})
            answer = connection.getresponse()
            text = answer.read(most + 1)
        finally:
            watchdog.cancel()
    except (http.client.HTTPException, OSError) as error:
        if late.is_set():
            raise TimeoutError("the answer took too long") from None
        raise error if isinstance(error, OSError) else ConnectionError("the answer could not be read") from None
    finally:
        connection.close()
    if late.is_set():
        raise TimeoutError("the answer took too long")
    if answer.status != 200:
        raise urllib.error.HTTPError(url, answer.status, answer.reason, answer.headers, io.BytesIO(text[:10_000]))
    if len(text) > most:
        raise Refused("the answer is too large")
    try:
        found = json.loads(text, parse_constant=_no_such_number)
    except (ValueError, RecursionError):
        found = None
    if not isinstance(found, dict):
        raise Refused("the answer is not in the right form")
    return found


def _no_such_number(text: str):
    raise ValueError(f"{text} is not a number")


def _get(url: str) -> dict:
    return _load(url, 30)


def post(base: str, path: str, body: dict) -> dict:
    """Raises Refused with the sensor's own reason when it says no."""
    try:
        return _load(base.rstrip("/") + path, 120, body)
    except urllib.error.HTTPError as error:
        raise Refused(f"the sensor answered {error.code}: {reason_of(error)}") from None


def reason_of(error: urllib.error.HTTPError) -> str:
    try:
        return str(json.loads(error.read())["error"])[:500]
    except (KeyError, TypeError, ValueError, RecursionError):
        return "no reason given"


def check_advert(base: str, get=_get, now: int | None = None, withdrawals: list[dict] = (), known=None,
                 expect: str | None = None) -> dict:
    """The advert, once whoever answers has shown that it holds the sensor's key. `expect` is the sensor_id you chose from a
    list: name it whenever you go through a gateway, which could pass you on to another sensor."""
    base, now, nonce = base.rstrip("/"), int(now or time.time()), os.urandom(16).hex()
    advert = documents.check_advert(get(f"{base}/v3/advert"), now, withdrawals, known)
    if expect is not None and advert["sensor_id"] != expect:
        raise Refused("another sensor answered than the one you asked for")
    try:
        answer = get(f"{base}/v3/live?nonce={nonce}")
    except urllib.error.HTTPError:
        raise Refused("whoever answered does not show that it holds the sensor's key") from None
    return {**advert, "last_hour": documents.check_live(answer, advert, nonce, now)["last_hour"]}


def check_sensor(base: str, get=_get, now: int | None = None, withdrawals: list[dict] = (), known: list[dict] | None = None,
                 look_up=payments.look_up, expect: str | None = None) -> dict:
    """Asks the sensor at `base` (http://[address]:port) for all it gives for free, and tests it.

    `known` is the owner chain from an earlier check. Not tested here: that the sensor measures correctly, and where it stands.
    """
    base, now = base.rstrip("/"), int(now or time.time())
    advert = check_advert(base, get, now, withdrawals, known, expect)
    host, warnings = urllib.parse.urlsplit(base).hostname, []
    try:
        direct = ipaddress.ip_address(host) == ipaddress.ip_address(advert["address"])
    except ValueError:
        direct = False
    try:
        sample = get(f"{base}/v3/sample")
    except urllib.error.HTTPError as error:
        if error.code == 404:
            raise Refused("it has no signed sample yet; a new sensor has one after its first full hour") from None
        raise
    readings, _ = proof.check_bundle(sample, advert["sensor_key"])
    if not readings:
        raise Refused("the sensor sent no sample")
    recorded = check_hours(get(f"{base}/v3/hours"), advert, look_up, now)
    if any(service.get("simulated") for service in advert["services"]):
        warnings.append("The seller says these readings are made up.")
    if not direct:
        warnings.append("You reached the sensor at another address than its own, such as a gateway.")
    if advert["last_hour"]["start"] < now - 3 * proof.HOUR:
        warnings.append("The newest signed hour is old.")
    if recorded["with_receipt"] and recorded["looked_up"] != receipts.IN_BLOCK:
        warnings.append(f"The blockchain record of a signed hour: {recorded['looked_up']}.")
    if recorded["with_receipt"] < recorded["signed"]:
        warnings.append(f"Signed hours not recorded on the blockchain: {recorded['signed'] - recorded['with_receipt']} of the "
                        f"last {recorded['signed']}.")
    return {"sensor_id": advert["sensor_id"], "sensor_key": advert["sensor_key"], "address": advert["address"], "direct": direct,
            "pay_to": advert["owner"]["pay_to"], "owners": advert["owners"], "services": advert["services"], "sample": readings,
            "last_hour": advert["last_hour"], "blockchain": recorded, "warnings": warnings}


@reads_strangers
def check_hours(answer: dict, advert: dict, look_up=payments.look_up, now: int | None = None) -> dict:
    """Checks the signed hours and their receipts offline, and looks up the transactions of the newest, the oldest and one
    more receipt. One at random, so a history that was made up later can't be hidden behind two good ends."""
    try:
        hours, slips = answer["hours"], answer["receipts"]
        if not hours or len(hours) != len(slips) or len(hours) > 1000:
            raise Refused("the list of signed hours is not in the right form")
        slipped, found = {}, {}
        for hour, slip in zip(hours, slips):
            body = documents._open(hour, "hour", "sensor_key")
            if body["sensor_key"] != advert["sensor_key"] or body["start"] in found:
                raise Refused("a signed hour is from another sensor, or is there twice")
            if type(body["start"]) is not int or body["start"] % proof.HOUR or now and body["start"] + proof.HOUR > now + 600:
                raise Refused("a signed hour is dated in the future")
            found[body["start"]] = proof.fingerprint(hour)
            if slip is not None:
                receipts.check(slip, found[body["start"]])
                slipped[body["start"]] = slip
        if found.get(advert["last_hour"]["start"]) != advert["last_hour"]["fingerprint"]:
            raise Refused("the sensor gives two versions of its newest hour")
    except (KeyError, TypeError):
        raise Refused("the list of signed hours is not in the right form") from None
    states = {start: receipts.on_chain(slipped[start], found[start], look_up, start)
              for start in {max(slipped), min(slipped), random.choice(list(slipped))}} if slipped else {}
    state = states[max(slipped)] if slipped else receipts.MISSING
    return {"looked_up": next((other for other in states.values() if other != receipts.IN_BLOCK), state),
            "signed": len(hours), "with_receipt": sum(slip is not None for slip in slips), "newest_receipt": state,
            "fingerprints": found}
