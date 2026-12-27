"""Records the hourly fingerprint at Timestamped (POST /timestamp/batch).

Off unless TIMESTAMPED_API_KEY is set: a record is permanent and counts toward the account's allowance. Without the
key nothing is sent. The fingerprint is all that leaves the sensor: no reading, no salt, no address.
"""
import json
import os
import urllib.error
import urllib.request

from .encoding import sha256
from .store import Store

API = "https://timestamped.io/api/v1"


def request_for(sensor_key: str, fingerprint: str) -> tuple[dict, dict]:
    stream = f"sensora-{sensor_key[:40]}"
    body = {"items": [{"file_hash": fingerprint, "stream_id": stream}], "method": "merkle"}
    # Made from the content, so the same hour sent twice after a lost answer is recorded once.
    return body, {"Idempotency-Key": sha256(stream.encode(), b"/", fingerprint.encode()).hex()}


def _post(body: dict, headers: dict, api_key: str) -> dict:
    request = urllib.request.Request(f"{API}/timestamp/batch", json.dumps(body).encode(), {
        **headers, "Authorization": f"Bearer {api_key}", "Content-Type": "application/json", "User-Agent": "sensora"})
    with urllib.request.urlopen(request, timeout=30) as answer:
        return json.loads(answer.read())


def record_hours(store: Store, sensor_key: str, post=_post) -> int:
    """Sends every hour not recorded yet, oldest first. Stops at the first failure; the next call goes on from there."""
    api_key = os.environ.get("TIMESTAMPED_API_KEY")
    if not api_key:
        return 0
    sent = 0
    for start, fingerprint in store.unrecorded():
        body, headers = request_for(sensor_key, fingerprint)
        try:
            batch = post(body, headers, api_key)["batch_id"]
        except (urllib.error.URLError, TimeoutError, KeyError, ValueError):
            break
        store.recorded(start, batch)
        sent += 1
    return sent
