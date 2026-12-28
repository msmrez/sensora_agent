"""What a sensor answers at its own IPv6 address.

Free:
GET /v3/advert            who it is, what it offers, who owns it; signed again every hour
GET /v3/live?nonce=...    the caller's own random number, signed now: shows that the sensor's key is really here
GET /v3/sample            one reading that is at least a week old, or from the first hour of a younger sensor, with its proof
GET /v3/hours             the signed hours of the last week and their blockchain receipts, but no readings

Paid, when the settings name a price (see selling.py for the steps):
POST /v3/quote     a signed order -> a signed price, where to pay and the memo
POST /v3/readings  {"quote", "claim", "page"} -> the readings, sealed for the buyer, once the payment is found

Through a payment channel, when the settings have one (see channel.py). Only on a direct connection, never through a gateway:
POST /v3/channel/terms, refund, start, look, buy and close
"""
import re
import time
import urllib.parse

from . import documents, proof, selling, web
from .documents import Refused
from .keys import Key
from .store import Store


CHANNEL = "/v3/channel/"


class Shop:
    """One sensor's web side. `advert` is replaced as the sensor signs new ones."""

    def __init__(self, key: Key, store: Store, advert: dict, seller: selling.Seller | None = None, channels=None):
        self.key, self.store, self.advert, self.seller, self.channels = key, store, advert, seller, channels

    def get(self, target: str, now: int | None = None) -> tuple[int, dict]:
        now, parts = int(now or time.time()), urllib.parse.urlsplit(target)
        if parts.path == "/v3/advert":
            return 200, self.advert
        if parts.path == "/v3/live":
            nonce = urllib.parse.parse_qs(parts.query).get("nonce", [""])[0]
            if not re.fullmatch(r"[0-9a-f]{32,64}", nonce):
                return 400, {"error": "Send ?nonce= with 32 to 64 random hex digits."}
            return 200, documents.live(self.key, self.advert["address"], nonce, self.store.last_hour(), now)
        if parts.path == "/v3/hours":
            hours = self.store.hours()
            return 200, {"hours": hours, "receipts": [self.store.receipt(hour["start"]) for hour in hours]}
        if parts.path == "/v3/sample":
            hour = self.store.sample_hour(now)
            if not hour:
                return 404, {"error": "No signed hour yet. The first sample comes when the current hour ends."}
            return 200, proof.bundle(hour, self.store.rows(hour["start"]), [0])
        return 404, {"error": "Not found."}

    def post(self, target: str, body: dict, now: int | None = None, caller: str = "") -> tuple[int, dict]:
        now = int(now or time.time())
        by_channel = target.startswith(CHANNEL)
        if target not in ("/v3/quote", "/v3/readings") and not by_channel:
            return 404, {"error": "Not found."}
        if (self.channels if by_channel else self.seller) is None:
            return 404, {"error": "This sensor has no payment channels." if by_channel else "This sensor sells nothing."}
        try:
            if by_channel:
                return 200, self.channels.post(target.removeprefix(CHANNEL), body, now, caller)
            if target == "/v3/quote":
                quote = self.seller.quote(body, now, caller)
                return 200, {"quote": quote, "memo": selling.memo(quote)}
            return 200, self.seller.collect(body.get("quote"), body.get("claim"), body.get("page", 0), now, caller)
        except selling.NotYet as reason:
            return reason.status, {"error": str(reason)}
        except Refused as reason:
            return 400, {"error": str(reason)}
        except (AttributeError, KeyError, TypeError, ValueError):
            return 400, {"error": "The request is not in the right form."}


def make_server(host: str, port: int, shop: Shop):
    return web.serve(host, port, lambda target, caller: shop.get(target), lambda target, body, caller: shop.post(target, body, None, caller))
