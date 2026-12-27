"""Selling readings, by the hour, day or month, to a person's app or an AI agent. Both sides are here.

1. order    the buyer signs what it wants: whole hours, from and to
2. quote    the sensor signs the price, the owner's payment address, a digest of the exact data, and a last time to pay
3. payment  the buyer's own wallet pays that address, with the quote's memo in the same transaction
4. claim    the buyer signs the transaction id, and gets the readings, a day at a time

The memo is a hash of the quote, so a payment counts for one quote only and says nothing about the data in public.
The buyer's key is in the quote, so someone who sees the payment on the blockchain cannot collect the readings.
The sensor keeps nothing until a payment is found, so asking for quotes costs it nothing.
"""
import time as clock

from . import payments, proof, receipts, sealed, web
from .documents import VERSION, Refused, _open, _signed, reads_strangers
from .encoding import canonical, sha256
from .keys import Key
from .proof import HOUR
from .store import Store

MOST_HOURS = 31 * 24
PAGE = 6_000_000          # bytes of readings in one answer, or one hour if that is more
BIGGEST_HOUR = 12_000_000  # bytes; buyers accept answers of 25 MB
PAY_WITHIN = 900          # seconds
CLAIM_WITHIN = 7 * 86400  # seconds after that
UNCONFIRMED_LIMIT = 1_000_000  # satoshis, about $0.14 in November 2026; a larger payment must be in a block first


class NotYet(Exception):
    """Try again later. `status` is the web answer to give."""

    def __init__(self, status: int, reason: str):
        super().__init__(reason)
        self.status = status


def digest(fingerprints: list[str]) -> str:
    return sha256(b"sensora/3/data\n", *(bytes.fromhex(f) for f in fingerprints)).hex()


def memo(quote: dict) -> str:
    return payments.MEMO + sha256(canonical(quote)).hex()


def order(buyer: Key, sensor_key: str, start: int, end: int) -> dict:
    return _signed(buyer, "order", {"v": VERSION, "type": "order", "buyer_key": buyer.public, "sensor_key": sensor_key,
                                    "from": start, "to": end})


def claim(buyer: Key, quote: dict, txid: str) -> dict:
    return _signed(buyer, "claim", {"v": VERSION, "type": "claim", "buyer_key": buyer.public, "memo": memo(quote),
                                    "txid": txid})


def _pages(hours: list[dict], size_of) -> list[list[dict]]:
    pages, size = [], PAGE
    for hour in hours:
        more = size_of(hour["start"])
        if size + more > PAGE:
            pages.append([])
            size = 0
        pages[-1].append(hour)
        size += more
    return pages


class Seller:
    """The sensor's side. `pay_to` comes from the owner's signed statement; no wallet key is here."""

    def __init__(self, sensor: Key, store: Store, pay_to: str, sats_per_reading: int, look_up=payments.look_up,
                 lookups_a_minute: int = 120, unconfirmed_limit: int = UNCONFIRMED_LIMIT):
        if type(sats_per_reading) is not int or sats_per_reading < 1:
            raise ValueError("price_sats_per_reading must be a whole number of 1 or more")
        self.sensor, self.store, self.pay_to, self.price = sensor, store, pay_to, sats_per_reading
        self.look_up, self.unconfirmed_limit = look_up, unconfirmed_limit
        self.limit = web.Limit(lookups_a_minute // 2, lookups_a_minute)  # a gateway brings many buyers from one address

    def quote(self, signed_order: dict, now: int) -> dict:
        body = _open(signed_order, "order", "buyer_key")
        start, end = body.get("from"), body.get("to")
        if body.get("sensor_key") != self.sensor.public:
            raise Refused("this order is for another sensor")
        if type(start) is not int or type(end) is not int or start % HOUR or end % HOUR or not 0 <= start < end:
            raise Refused("from and to must be whole hours, in seconds since 1970, with from before to")
        if end - start > MOST_HOURS * HOUR:
            raise Refused("one order covers 31 days at most")
        hours = self.store.closed(start, end)
        if not hours:
            raise Refused("this sensor has no signed readings in that time")
        if any(self.store.size(hour["start"]) > BIGGEST_HOUR for hour in hours):
            raise Refused("an hour in that time is too large to send")  # said before anyone pays
        count = sum(hour["count"] for hour in hours)
        return _signed(self.sensor, "quote", {
            "v": VERSION, "type": "quote", "sensor_key": self.sensor.public, "buyer_key": body["buyer_key"],
            "from": start, "to": end, "hours": len(hours), "readings": count,
            "data": digest([proof.fingerprint(hour) for hour in hours]), "price_sats": count * self.price,
            "pay_to": self.pay_to, "pay_before": now + PAY_WITHIN})

    def collect(self, quote: dict, signed_claim: dict, page: int, now: int, caller: str = "") -> dict:
        terms = _open(quote, "quote", "sensor_key")
        asked = _open(signed_claim, "claim", "buyer_key")
        if terms["sensor_key"] != self.sensor.public or asked["buyer_key"] != terms["buyer_key"]:
            raise Refused("this claim was not signed by the buyer in the quote")
        if asked["memo"] != memo(quote):
            raise Refused("this claim is for another quote")
        txid = asked["txid"]
        if not self.store.sold(txid, asked["memo"]):
            if now > terms["pay_before"] + CLAIM_WITHIN:
                raise Refused("this quote is too old")
            if not self.limit.allows(caller):
                raise NotYet(429, "Too many claims just now. Try again in a minute.")
            self._find_payment(terms, txid, asked["memo"])
            self.store.add_sale(txid, asked["memo"], terms["price_sats"], now)
        # Hours that were signed after the quote are not part of it, even when they fall in its range.
        hours = self.store.closed(terms["from"], terms["to"])[:terms["hours"]]
        if digest([proof.fingerprint(hour) for hour in hours]) != terms["data"]:
            raise Refused("this sensor no longer has the readings in the quote")
        pages = _pages(hours, self.store.size)
        if type(page) is not int or not 0 <= page < len(pages):
            raise Refused("there is no such page")
        chosen = pages[page]
        return {"page": page, "pages": len(pages), "sealed": sealed.seal(terms["buyer_key"], {"hours": [
            {**proof.whole(hour, self.store.rows(hour["start"])), "receipt": self.store.receipt(hour["start"])}
            for hour in chosen]})}

    def _find_payment(self, terms: dict, txid: str, note: str) -> None:
        try:
            raw, mined = self.look_up(txid)
        except payments.Unreachable:
            raise NotYet(503, "The payment cannot be looked up right now. Try again soon.") from None
        except (TypeError, ValueError) as error:
            raise Refused(str(error)) from None
        if raw is None:
            raise NotYet(402, "This payment is not on the network yet. Try again soon.")
        if not payments.pays(raw, terms["pay_to"], terms["price_sats"], note):
            raise Refused("this transaction does not pay the quote")
        if not mined and terms["price_sats"] > self.unconfirmed_limit:
            raise NotYet(402, "A payment of this size counts once it is in a block. Try again later.")


# --- the buyer's side ---------------------------------------------------------

@reads_strangers
def check_quote(quote: dict, advert: dict, wanted: dict, most_sats: int, now: int) -> dict:
    """What to test before paying. `advert` must already be checked. Returns what to pay."""
    terms = _open(quote, "quote", "sensor_key")
    if terms["sensor_key"] != advert["sensor_key"]:
        raise Refused("the quote is from another sensor")
    if terms["pay_to"] != advert["owner"]["pay_to"]:
        raise Refused("the quote asks to pay someone other than the sensor's owner")
    if any(terms[name] != wanted[name] for name in ("buyer_key", "from", "to")):
        raise Refused("the quote is not for what was ordered")
    price, count = terms["price_sats"], terms["readings"]
    if type(price) is not int or type(count) is not int or count < 1 or price < 1:
        raise Refused("the quote is not in the right form")
    if price not in [count * service["price_sats_per_reading"] for service in advert["services"]
                     if service.get("price_sats_per_reading")]:
        raise Refused("the price is not the one in the sensor's advert")
    if price > most_sats:
        raise Refused(f"the price of {price} satoshis is over the limit of {most_sats}")
    if type(terms["pay_before"]) is not int or terms["pay_before"] <= now:
        raise Refused("the quote has run out")
    return {"address": terms["pay_to"], "satoshis": price, "memo": memo(quote), "pay_before": terms["pay_before"],
            "readings": terms["readings"]}


@reads_strangers
def check_delivery(quote: dict, hours: list[dict], look_up=payments.look_up) -> dict:
    """The bought readings, if they are exactly what the quote promised. Raises Refused otherwise.

    An hour that is not on the blockchain is still delivered, with a warning: the sensor signed it, but nothing shows when.
    """
    terms = _open(quote, "quote", "sensor_key")
    readings, fingerprints, record, warnings, before = [], [], [], [], None
    for hour in hours:
        items, fingerprint = proof.check_whole(hour, terms["sensor_key"])
        start, previous = hour["hour"]["start"], hour["hour"]["previous"]
        if not terms["from"] <= start < terms["to"] or start % HOUR or record and start <= record[-1]["start"]:
            raise Refused("the sensor sent hours other than the ones that were ordered")
        if before is not None and previous != before:
            warnings.append(f"The hour that starts at {start} does not follow the one before it: signed hours are missing.")
        readings += items
        fingerprints.append(fingerprint)
        record.append({"start": start, "readings": len(items), "recorded": receipts.on_chain(
            hour.get("receipt"), fingerprint, look_up, start)})
        before = fingerprint
    if digest(fingerprints) != terms["data"] or len(readings) != terms["readings"]:
        raise Refused("the readings are not the ones that were paid for")
    for state in (receipts.MISSING, receipts.UNKNOWN, receipts.LATE):
        count = sum(item["recorded"] == state for item in record)
        if count:
            warnings.append(f"{count} of {len(record)} hours: {'not recorded on the blockchain' if state == receipts.MISSING else state}.")
    return {"readings": readings, "hours": record, "warnings": warnings}


def collect_all(post, buyer: Key, quote: dict, txid: str, look_up=payments.look_up, wait=clock.sleep) -> dict:
    """`post(path, body)` asks the sensor. Fetches every page, opens it and checks the whole."""
    signed_claim, hours, page, pages = claim(buyer, quote, txid), [], 0, 1
    while page < pages:
        for tries in range(12, -1, -1):
            try:
                answer = post("/v3/readings", {"quote": quote, "claim": signed_claim, "page": page})
                break
            except Refused as reason:  # a gateway passes on so many requests a minute: keep what is here, and go on
                if not (page and tries and "answered 429" in str(reason)):
                    raise
                wait(10)
        try:
            pages = min(int(answer["pages"]), MOST_HOURS)
            hours += sealed.unseal(buyer, answer["sealed"])["hours"]
        except (AttributeError, KeyError, OverflowError, TypeError, ValueError) as reason:
            raise reason if isinstance(reason, Refused) else Refused("the delivery is not in the right form") from None
        page += 1
    return check_delivery(quote, hours, look_up)
