"""Readings and their hourly proof.

Each reading gets a secret random salt, so nobody can find it by trying every possible value against the public proof.
The readings of one hour form a Merkle tree (RFC 9162). The sensor signs one document with the root, and only the
SHA-256 of that document is recorded in public. A buyer of any reading gets its salt and its path to the root.
"""
import os

from .documents import VERSION, Refused, _open, _signed, reads_strangers
from .encoding import canonical, sha256
from .keys import Key

HOUR = 3600


def reading(time: int, kind: str, values: dict[str, str]) -> dict:
    return {"time": time, "kind": kind, "values": values}


def new_salt() -> str:
    return os.urandom(32).hex()


def leaf(item: dict, salt: str) -> bytes:
    data = bytes.fromhex(salt)
    if len(data) != 32:
        raise ValueError("a salt is 32 bytes")
    return sha256(b"\0", data, canonical(item))


def _split(size: int) -> int:
    half = 1
    while half * 2 < size:
        half *= 2
    return half


def root(leaves: list[bytes]) -> bytes:
    if len(leaves) == 1:
        return leaves[0]
    half = _split(len(leaves))
    return sha256(b"\1", root(leaves[:half]), root(leaves[half:]))


def path(leaves: list[bytes], index: int) -> list[str]:
    if len(leaves) == 1:
        return []
    half = _split(len(leaves))
    if index < half:
        return path(leaves[:half], index) + [root(leaves[half:]).hex()]
    return path(leaves[half:], index - half) + [root(leaves[:half]).hex()]


def root_from_path(node: bytes, index: int, size: int, steps: list[str]) -> bytes:
    if not 0 <= index < size:
        raise ValueError("no such reading in this hour")
    if size == 1:
        if steps:
            raise ValueError("the path is too long")
        return node
    if not steps:
        raise ValueError("the path is too short")
    half, other = _split(size), bytes.fromhex(steps[-1])
    if index < half:
        return sha256(b"\1", root_from_path(node, index, half, steps[:-1]), other)
    return sha256(b"\1", other, root_from_path(node, index - half, size - half, steps[:-1]))


def hour_document(sensor: Key, start: int, leaves: list[bytes], previous: str | None) -> dict:
    """`previous` is the fingerprint of the hour before, so a missing or replaced hour shows."""
    if start % HOUR:
        raise ValueError("an hour starts on the hour")
    return _signed(sensor, "hour", {"v": VERSION, "type": "hour", "sensor_key": sensor.public, "start": start,
                                    "count": len(leaves), "root": root(leaves).hex(), "previous": previous})


def fingerprint(hour: dict) -> str:
    """The only thing that is recorded in public."""
    return sha256(canonical(hour)).hex()


def bundle(hour: dict, rows: list[tuple[dict, str]], wanted: list[int]) -> dict:
    """What a buyer receives: the chosen readings of one hour, each with its salt and path."""
    leaves = [leaf(item, salt) for item, salt in rows]
    return {"hour": hour, "readings": [{"reading": rows[i][0], "salt": rows[i][1], "index": i,
                                        "path": path(leaves, i)} for i in wanted]}


@reads_strangers
def check_bundle(data: dict, sensor_key: str) -> tuple[list[dict], str]:
    """Returns the readings and the fingerprint to look up in public, or raises Refused."""
    body = _open(data.get("hour"), "hour", "sensor_key")
    if body["sensor_key"] != sensor_key:
        raise Refused("these readings were signed by another sensor")
    items = []
    for entry in data["readings"]:
        item = entry["reading"]
        try:
            top = root_from_path(leaf(item, entry["salt"]), entry["index"], body["count"], entry["path"]).hex()
        except (KeyError, TypeError, ValueError) as error:
            raise Refused(f"a reading's proof cannot be read: {error}") from None
        if top != body["root"]:
            raise Refused("a reading does not match what the sensor signed")
        if not body["start"] <= item["time"] < body["start"] + HOUR:
            raise Refused("a reading is from another hour")
        items.append(item)
    return items, fingerprint(data["hour"])


def whole(hour: dict, rows: list[tuple[dict, str]]) -> dict:
    """All readings of an hour. No paths are needed: the buyer works out the root itself."""
    return {"hour": hour, "readings": [{"reading": item, "salt": salt} for item, salt in rows]}


@reads_strangers
def check_whole(data: dict, sensor_key: str) -> tuple[list[dict], str]:
    """As check_bundle, for `whole`: also proves that no reading of the hour was left out."""
    body = _open(data.get("hour"), "hour", "sensor_key")
    if body["sensor_key"] != sensor_key:
        raise Refused("these readings were signed by another sensor")
    try:
        items = [entry["reading"] for entry in data["readings"]]
        leaves = [leaf(entry["reading"], entry["salt"]) for entry in data["readings"]]
        good = bool(leaves) and len(leaves) == body["count"] and root(leaves).hex() == body["root"] and all(
            body["start"] <= item["time"] < body["start"] + HOUR for item in items)
    except (KeyError, TypeError, ValueError):
        good = False
    if not good:
        raise Refused("an hour's readings do not match what the sensor signed")
    return items, fingerprint(data["hour"])
