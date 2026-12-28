"""What the owner and the sensor sign.

owner     the first owner's wallet: "this sensor key is mine, pay me at this address"
change    the present owner's wallet: "from now on this sensor key, this wallet and this address" (sold, or key replaced)
accept    the new owner's wallet, when the owner changes: "yes, I take it". Nobody can be named owner without it
withdraw  the present owner's wallet: "stop selling this sensor" (stolen or broken)
advert    the sensor: "I am at this address, I offer this, and this is my chain of owners"
live      the sensor, for one caller: "I am here now", with the caller's own random number in it

A sensor's identity is made from its first key and its first owner's wallet key together. Someone who steals a sensor
has its key but not the wallet's, so they can only make a new identity, with no history. They cannot take over this one:
every later owner, wallet or sensor key needs the signature of the owner before.

The wallet key never goes on the sensor. If the owner loses the wallet key, nobody can change the owner any more.

The key called the owner's wallet does not have to hold money. The owner can sign with a key made only for this, and name an
address of any wallet of theirs to be paid at. Nobody else can name one, because it is inside what the owner signs.
"""
import functools
import re

from . import address, payments
from .encoding import canonical, sha256
from .keys import Key, bsv_address, public_der, verify

VERSION = 3
CLOCK_SLACK = 600
ADVERT_LIFE = 86400      # seconds; a sensor signs a new advert every hour
LIVE_LIFE = 600
MOST_OWNERS = 100


class Refused(ValueError):
    """A document that must not be trusted, with the reason in plain words."""


def reads_strangers(work):
    """For whatever reads what a stranger sent: a wrong form is a refusal like any other, so callers expect one error."""
    @functools.wraps(work)
    def safe(*args, **more):
        try:
            return work(*args, **more)
        except Refused:
            raise
        except (AttributeError, IndexError, KeyError, OverflowError, RecursionError, TypeError, ValueError):
            raise Refused("what was sent is not in the right form") from None
    return safe


def _signed(key: Key, kind: str, body: dict) -> dict:
    return {**body, "signature": key.sign(kind, body)}


def _open(doc: dict, kind: str, signer_field: str) -> dict:
    if not isinstance(doc, dict) or doc.get("type") != kind or doc.get("v") != VERSION:
        raise Refused(f"not a Sensora {kind} document")
    body = {name: value for name, value in doc.items() if name != "signature"}
    if not verify(str(doc.get(signer_field)), kind, body, str(doc.get("signature"))):
        raise Refused(f"the signature on the {kind} document is wrong")
    return body


def _fresh(body: dict, now: int, life: int | None, name: str) -> None:
    if type(body.get("time")) is not int or body["time"] > now + CLOCK_SLACK:
        raise Refused(f"the {name} is dated in the future")
    if life is not None and body["time"] < now - life:
        raise Refused(f"the {name} is out of date")


# --- who owns the sensor ------------------------------------------------------

def _payable(pay_to: str) -> str:
    try:
        payments.pay_script(pay_to)
    except ValueError:
        raise Refused("the payment address is not a BSV address") from None
    return pay_to


def owner_statement(wallet: Key, sensor_public: str, now: int, pay_to: str | None = None) -> dict:
    """The first statement about a sensor. An owner chain is a list that starts with one. Without `pay_to`, the signing wallet is paid."""
    return _signed(wallet, "owner", {"v": VERSION, "type": "owner", "wallet_key": wallet.public,
                                     "sensor_key": sensor_public, "pay_to": _payable(pay_to or bsv_address(wallet.public)),
                                     "time": now})


def change_owner(wallet: Key, owners: list[dict], now: int, new_wallet_public: str | None = None,
                 new_sensor_public: str | None = None, pay_to: str | None = None) -> list[dict]:
    """The longer chain. `wallet` is the present owner's. Use it to sell a sensor, or to replace its key.

    Payments go to `pay_to`; without it, to the address they went to before, or to the new wallet at a sale.
    A sale needs a new sensor key too, since the old owner may have kept a copy of the old one, and then `accept_owner`."""
    present = check_owners(owners)
    if present["wallet_key"] != wallet.public:
        raise Refused("this is not the present owner's wallet")
    wallet_key = new_wallet_public or wallet.public
    if wallet_key != wallet.public and new_sensor_public in (None, present["sensor_key"]):
        raise Refused("a new owner needs a new sensor key: the old owner may have kept a copy of this one")
    pay_to = _payable(pay_to or (present["pay_to"] if wallet_key == wallet.public else bsv_address(wallet_key)))
    return owners + [_signed(wallet, "change", {
        "v": VERSION, "type": "change", "previous": _hash(owners[-1]), "signed_by": wallet.public, "wallet_key": wallet_key,
        "sensor_key": new_sensor_public or present["sensor_key"], "pay_to": pay_to, "time": now})]


def accept_owner(wallet: Key, owners: list[dict], sensor_public: str, pay_to: str | None = None) -> list[dict]:
    """Signed by the new owner, after the old one signed the change. `sensor_public` is the key that the new owner made on the
    sensor: the old one could have named a key of their own, and gone on signing readings. The same goes for `pay_to`."""
    if len(owners) < 2 or owners[-1].get("wallet_key") != wallet.public:
        raise Refused("this wallet is not named as the new owner")
    if owners[-1].get("sensor_key") != sensor_public:
        raise Refused("the old owner named another sensor key than the one you made")
    if owners[-1].get("pay_to") != (pay_to or bsv_address(wallet.public)):
        raise Refused("the old owner named another payment address than yours")
    done = owners[:-1] + [{**owners[-1], "accepted": wallet.sign("accept", owners[-1])}]
    check_owners(done)
    return done


def _hash(doc: dict) -> str:
    return sha256(canonical(doc)).hex()


@reads_strangers
def check_owners(owners: list[dict]) -> dict:
    """The sensor's identity and its present owner: sensor_id, sensor_key, wallet_key, pay_to, since."""
    if not isinstance(owners, list) or not 0 < len(owners) <= MOST_OWNERS:
        raise Refused("the owner chain is not in the right form")
    try:
        present = _open(owners[0], "owner", "wallet_key")
        identity = sha256(b"sensora/3/id\n", bytes.fromhex(present["wallet_key"]), bytes.fromhex(present["sensor_key"])).hex()
        public_der(present["sensor_key"])
        used = {present["sensor_key"]}
        for before, doc in zip(owners, owners[1:]):
            old, change = present, {name: value for name, value in doc.items() if name != "accepted"}
            present = _open(change, "change", "signed_by")
            if present["signed_by"] != old["wallet_key"] or present["previous"] != _hash(before):
                raise Refused("a change of owner was not signed by the owner before")
            public_der(present["sensor_key"])
            if present["sensor_key"] != old["sensor_key"] and present["sensor_key"] in used:
                raise Refused("a sensor key that was replaced can't come back")
            used.add(present["sensor_key"])
            if present["wallet_key"] != old["wallet_key"]:
                if present["sensor_key"] == old["sensor_key"]:
                    raise Refused("a new owner needs a new sensor key")
                if not verify(present["wallet_key"], "accept", change, str(doc.get("accepted"))):
                    raise Refused("the new owner has not accepted the sensor")
        for doc in owners:
            _payable(doc["pay_to"])
        return {"sensor_id": identity, "since": present["time"],
                **{name: present[name] for name in ("sensor_key", "wallet_key", "pay_to")}}
    except (KeyError, TypeError, AttributeError):
        raise Refused("the owner chain is not in the right form") from None


def continues(owners: list[dict], known: list[dict]) -> bool:
    """Whether `owners` is `known`, or `known` with later changes. An owner who signs the first statement twice makes two
    documents that say the same, so the first one counts by its keys. The same goes for a new owner who accepts twice."""
    def said(chain):
        return [{name: value for name, value in doc.items() if name != "accepted"} for doc in chain[1:len(known)]]
    return (len(owners) >= len(known) and said(owners) == said(known)
            and all(owners[0][name] == known[0][name] for name in ("wallet_key", "sensor_key")))


def withdrawal(wallet: Key, owners: list[dict], now: int) -> dict:
    return _signed(wallet, "withdraw", {"v": VERSION, "type": "withdraw", "wallet_key": wallet.public, "owners": owners,
                                        "time": now})


def withdrawn(owners: list[dict], items: list[dict]) -> bool:
    """Whether a present or later owner has withdrawn the sensor. A newer change by the owner brings it back."""
    for item in items:
        try:
            body = _open(item, "withdraw", "wallet_key")
            if check_owners(body["owners"])["wallet_key"] == body["wallet_key"] and continues(body["owners"], owners):
                return True
        except (KeyError, TypeError, Refused):
            continue  # anyone can send a false withdrawal
    return False


# --- what the sensor says -----------------------------------------------------

def advert(sensor: Key, owners: list[dict], prefix: str, modifier: bytes, port: int, services: list[dict], now: int,
           area: str | None = None, exact_area: bool = False, collisions: int = 0) -> dict:
    """`area` is a geohash. It is cut to 5 characters (about 5 km) unless the seller asks for the exact one."""
    return _signed(sensor, "advert", {
        "v": VERSION, "type": "advert", "sensor_key": sensor.public,
        "address": address.make(prefix, modifier, public_der(sensor.public), collisions),
        "modifier": modifier.hex(), "collisions": collisions, "port": port,
        "area": (area[:9] if exact_area else area[:5]) if area else None, "services": services, "owners": owners, "time": now})


@reads_strangers
def check_advert(doc: dict, now: int, withdrawals: list[dict] = (), known: list[dict] | None = None,
                 life: int | None = ADVERT_LIFE) -> dict:
    """Everything a buyer or an indexer can test offline. Returns the advert with `sensor_id` and `owner` added.

    `known` is the owner chain seen before for this sensor. With it, an old or a rival chain is refused, so a returning
    buyer notices a thief who uses a replaced key.
    """
    body = _open(doc, "advert", "sensor_key")
    _fresh(body, now, life, "advert")
    try:
        belongs = address.check(body["address"], bytes.fromhex(body["modifier"]), public_der(body["sensor_key"]),
                                body["collisions"])
    except (KeyError, TypeError, ValueError):
        belongs = False
    if not belongs:
        raise Refused("the IPv6 address was not made from the sensor's key")
    _check_services(body.get("services"))
    owner = check_owners(body.get("owners"))
    if owner["sensor_key"] != body["sensor_key"]:
        raise Refused("the owner's statement is about another sensor key")
    if known is not None and not continues(body["owners"], known):
        raise Refused("the owner is not the one known before, and the known owner did not sign the change")
    if withdrawn(body["owners"], withdrawals):
        raise Refused("the owner has withdrawn this sensor")
    return {**body, "sensor_id": owner["sensor_id"], "owner": owner}


def _check_services(services: list[dict]) -> None:
    """Names are short plain words, since people and AI assistants read them; a price is a whole number."""
    good = isinstance(services, list) and 0 < len(services) <= 20 and all(
        isinstance(s, dict) and isinstance(s.get("kind"), str) and re.fullmatch(r"[a-z0-9_]{1,40}", s["kind"])
        and (s.get("price_sats_per_reading") is None or type(s["price_sats_per_reading"]) is int
             and 0 < s["price_sats_per_reading"] < 2 ** 50)
        and isinstance(s.get("simulated", False), bool) and type(s.get("every_seconds", 1)) is int for s in services)
    if not good:
        raise Refused("the advert's services are not in the right form")


def newest(adverts: list[dict]) -> dict[str, dict]:
    """The current advert of each sensor, by identity. `adverts` are checked ones, in the order they were seen."""
    current: dict[str, dict] = {}
    for doc in adverts:
        known = current.get(doc["sensor_id"])
        if known is None:
            current[doc["sensor_id"]] = doc
        elif continues(doc["owners"], known["owners"]) and (
                len(doc["owners"]) > len(known["owners"]) or doc["time"] > known["time"]):
            current[doc["sensor_id"]] = doc
    return current


def live(sensor: Key, address_: str, nonce: str, last_hour: dict | None, now: int) -> dict:
    """`last_hour` is {"start", "fingerprint"} of the newest signed hour."""
    return _signed(sensor, "live", {"v": VERSION, "type": "live", "sensor_key": sensor.public, "address": address_,
                                    "nonce": nonce, "last_hour": last_hour, "time": now})


@reads_strangers
def check_live(doc: dict, advert_: dict, nonce: str, now: int) -> dict:
    """Shows that whoever answers holds the sensor's key now, so a copy of old answers does not pass."""
    body = _open(doc, "live", "sensor_key")
    if body["sensor_key"] != advert_["sensor_key"] or body.get("nonce") != nonce or body.get("address") != advert_["address"]:
        raise Refused("whoever answered does not hold the sensor's key")
    _fresh(body, now, LIVE_LIFE, "answer")
    return body
