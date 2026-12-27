"""What a buyer, a person's app or an AI agent, tests before paying."""
import ipaddress
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

from . import documents, payments, proof, receipts
from .documents import Refused


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A sensor must answer itself. Otherwise it could send a buyer or an indexer to an address inside their network."""

    def redirect_request(self, *args, **kwargs):
        return None


_open_url = urllib.request.build_opener(_NoRedirect).open


def _load(request, seconds: float, most: int = 5_000_000) -> dict:
    """The JSON answer. `seconds` holds for the whole answer, so a sensor cannot keep a caller busy by dripping data."""
    end, data = time.monotonic() + seconds, b""
    with _open_url(request, timeout=min(seconds, 15)) as answer:
        while part := answer.read1(65536):
            data += part
            if len(data) > most:
                raise Refused("the answer is too large")
            if time.monotonic() > end:
                raise TimeoutError("the answer took too long")
    try:
        found = json.loads(data)
    except (ValueError, RecursionError):
        found = None
    if not isinstance(found, dict):
        raise Refused("the answer is not in the right form")
    return found


def _get(url: str) -> dict:
    return _load(url, 30)


def post(base: str, path: str, body: dict) -> dict:
    """Raises Refused with the sensor's own reason when it says no."""
    request = urllib.request.Request(base.rstrip("/") + path, json.dumps(body).encode(), {"Content-Type": "application/json"})
    try:
        return _load(request, 120)
    except urllib.error.HTTPError as error:
        try:
            reason = str(json.loads(error.read(10_000))["error"])
        except (KeyError, TypeError, ValueError):
            raise error from None
        raise Refused(f"the sensor answered {error.code}: {reason}") from None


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
    recorded = check_hours(get(f"{base}/v3/hours"), advert, look_up)
    if any(service.get("simulated") for service in advert["services"]):
        warnings.append("The seller says these readings are made up.")
    if not direct:
        warnings.append("You reached the sensor at another address than its own, such as a gateway.")
    if advert["last_hour"]["start"] < now - 3 * proof.HOUR:
        warnings.append("The newest signed hour is old.")
    if recorded["with_receipt"] < recorded["signed"]:
        warnings.append(f"{recorded['signed'] - recorded['with_receipt']} of the last {recorded['signed']} signed hours are "
                        "not recorded on the blockchain.")
    return {"sensor_id": advert["sensor_id"], "sensor_key": advert["sensor_key"], "address": advert["address"], "direct": direct,
            "pay_to": advert["owner"]["pay_to"], "owners": advert["owners"], "services": advert["services"], "sample": readings,
            "last_hour": advert["last_hour"], "blockchain": recorded, "warnings": warnings}


def check_hours(answer: dict, advert: dict, look_up=payments.look_up) -> dict:
    """Checks the signed hours and their receipts offline, and looks up the newest receipt's transaction."""
    try:
        hours, slips = answer["hours"], answer["receipts"]
        if not hours or len(hours) != len(slips) or len(hours) > 1000:
            raise Refused("the list of signed hours is not in the right form")
        newest_receipt, found = None, {}
        for hour, slip in zip(hours, slips):
            body = documents._open(hour, "hour", "sensor_key")
            if body["sensor_key"] != advert["sensor_key"] or body["start"] in found:
                raise Refused("a signed hour is from another sensor, or is there twice")
            found[body["start"]] = proof.fingerprint(hour)
            if slip is not None:
                receipts.check(slip, found[body["start"]])
                newest_receipt = max(newest_receipt or (0,), (body["start"], slip), key=lambda pair: pair[0])
        if found.get(advert["last_hour"]["start"]) != advert["last_hour"]["fingerprint"]:
            raise Refused("the sensor gives two versions of its newest hour")
    except (KeyError, TypeError):
        raise Refused("the list of signed hours is not in the right form") from None
    state = receipts.MISSING
    if newest_receipt:
        state = receipts.on_chain(newest_receipt[1], found[newest_receipt[0]], look_up)
    return {"signed": len(hours), "with_receipt": sum(slip is not None for slip in slips), "newest_receipt": state,
            "fingerprints": found}
