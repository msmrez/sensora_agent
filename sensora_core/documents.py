"""What the seller and the sensor sign.

owner     the seller's wallet: "this sensor key is mine, pay me at this address"
withdraw  the seller's wallet: "stop selling this sensor" (stolen, sold or broken)
advert    the sensor: "I am at this address, I offer this, my owner is ..."

The wallet key never goes on the sensor. A thief who takes the sensor gets no earnings and cannot change where
payments go, because the payment address is inside the statement that the wallet signed.
"""
from . import address
from .keys import Key, bsv_address, public_der, verify

VERSION = 3


class Refused(ValueError):
    """A document that must not be trusted, with the reason in plain words."""


def _signed(key: Key, kind: str, body: dict) -> dict:
    return {**body, "signature": key.sign(kind, body)}


def _open(doc: dict, kind: str, signer_field: str) -> dict:
    if not isinstance(doc, dict) or doc.get("type") != kind or doc.get("v") != VERSION:
        raise Refused(f"not a Sensora {kind} document")
    body = {name: value for name, value in doc.items() if name != "signature"}
    if not verify(str(doc.get(signer_field)), kind, body, str(doc.get("signature"))):
        raise Refused(f"the signature on the {kind} document is wrong")
    return body


def owner_statement(wallet: Key, sensor_public: str, now: int) -> dict:
    return _signed(wallet, "owner", {"v": VERSION, "type": "owner", "wallet_key": wallet.public,
                                     "sensor_key": sensor_public, "pay_to": bsv_address(wallet.public), "time": now})


def withdrawal(wallet: Key, sensor_public: str, now: int) -> dict:
    return _signed(wallet, "withdraw", {"v": VERSION, "type": "withdraw", "wallet_key": wallet.public,
                                        "sensor_key": sensor_public, "time": now})


def check_owner(statement: dict) -> dict:
    body = _open(statement, "owner", "wallet_key")
    if body["pay_to"] != bsv_address(body["wallet_key"]):
        raise Refused("the payment address does not belong to the wallet that signed")
    return body


def advert(sensor: Key, owner: dict, prefix: str, modifier: bytes, port: int, services: list[dict], now: int,
           area: str | None = None, collisions: int = 0) -> dict:
    """`area` is a geohash, cut to 4 characters (20 to 40 km): an advert can end up public for good."""
    return _signed(sensor, "advert", {
        "v": VERSION, "type": "advert", "sensor_key": sensor.public,
        "address": address.make(prefix, modifier, public_der(sensor.public), collisions),
        "modifier": modifier.hex(), "collisions": collisions, "port": port,
        "area": area[:4] if area else None, "services": services, "owner": owner, "time": now})


CLOCK_SLACK = 600


def check_advert(doc: dict, now: int, withdrawals: list[dict] = ()) -> dict:
    """Everything a buyer or an indexer can test offline. Returns the advert, or raises Refused."""
    body = _open(doc, "advert", "sensor_key")
    if type(body.get("time")) is not int or body["time"] > now + CLOCK_SLACK:
        raise Refused("the advert is dated in the future")  # it would beat every later advert in `newest`
    try:
        belongs = address.check(body["address"], bytes.fromhex(body["modifier"]), public_der(body["sensor_key"]),
                                body["collisions"])
    except (KeyError, TypeError, ValueError):
        belongs = False
    if not belongs:
        raise Refused("the IPv6 address was not made from the sensor's key")
    owner = check_owner(body.get("owner"))
    if owner["sensor_key"] != body["sensor_key"]:
        raise Refused("the owner's statement is about another sensor")
    for item in withdrawals:
        try:
            gone = _open(item, "withdraw", "wallet_key")
        except Refused:
            continue  # anyone can send a false withdrawal; only the owner's counts
        if (gone["sensor_key"] == body["sensor_key"] and gone["wallet_key"] == owner["wallet_key"]
                and gone["time"] >= owner["time"]):
            raise Refused("the owner has withdrawn this sensor")
    return body


def newest(adverts: list[dict]) -> dict[str, dict]:
    """The current advert of each sensor. The key is the identity, so a new address keeps the sensor's history."""
    current: dict[str, dict] = {}
    for doc in adverts:
        known = current.get(doc["sensor_key"])
        if known is None or doc["time"] > known["time"]:
            current[doc["sensor_key"]] = doc
    return current
