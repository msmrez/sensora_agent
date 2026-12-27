"""What a buyer, a person's app or an AI agent, tests before paying."""
import ipaddress
import json
import time
import urllib.error
import urllib.parse
import urllib.request

from . import documents, proof
from .documents import Refused


def _get(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=15) as answer:
        return json.loads(answer.read(5_000_000))


def post(base: str, path: str, body: dict) -> dict:
    """Raises Refused with the sensor's own reason when it says no."""
    request = urllib.request.Request(base.rstrip("/") + path, json.dumps(body).encode(), {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=60) as answer:
            return json.loads(answer.read(5_000_000))
    except urllib.error.HTTPError as error:
        try:
            reason = str(json.loads(error.read(10_000))["error"])
        except (KeyError, TypeError, ValueError):
            raise error from None
        raise Refused(f"the sensor answered {error.code}: {reason}") from None


def check_advert(base: str, get=_get, now: int | None = None, withdrawals: list[dict] = ()) -> dict:
    return documents.check_advert(get(f"{base.rstrip('/')}/v3/advert"), int(now or time.time()), withdrawals)


def check_sensor(base: str, get=_get, now: int | None = None, withdrawals: list[dict] = ()) -> dict:
    """Asks the sensor at `base` (http://[address]:port) for its advert and a sample and tests both.

    Not tested here: that the sample's fingerprint is on the blockchain (use Timestamped's checking tool with its
    receipt), that the sensor measures correctly, and where it stands.
    """
    base = base.rstrip("/")
    advert = check_advert(base, get, now, withdrawals)
    host = urllib.parse.urlsplit(base).hostname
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
    readings, fingerprint = proof.check_bundle(sample, advert["sensor_key"])
    if not readings:
        raise Refused("the sensor sent no sample")
    return {"sensor_key": advert["sensor_key"], "address": advert["address"], "direct": direct,
            "pay_to": advert["owner"]["pay_to"], "services": advert["services"], "sample": readings,
            "fingerprint": fingerprint}
