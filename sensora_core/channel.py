"""Buying readings through a payment channel, straight between a buyer's program and a sensor. The sensor's side is here, and
what both sides must work out in the same way; the buyer's side is in channel_buyer.py.

1. terms    the buyer asks; the sensor makes a key for this channel and signs the price, who is paid and until when
2. refund   the buyer prepares a deposit that moves only with both signatures. Before it is sent, the sensor signs a refund:
            all of it back to the buyer, valid only after the channel's end (lock time)
3. start    the buyer sends the deposit to the network. This is the first of two transactions on the blockchain
4. buy      for every batch the buyer signs a new closing payment, which gives the owner more and the buyer less. The sensor
            stores it and answers with the readings, sealed for this buyer
5. close    the sensor adds its own signature to the newest closing payment and sends it: the second transaction

The closing payments in between stay with the sensor. No miner is asked to replace one by another, since newer node software
refuses to hold a transaction that is not valid yet. An old one is no danger: only the sensor could complete it, and it pays
the sensor's owner less than the newest.

The sensor's channel keys can only pay the owner's address or give the buyer's money back. The owner's wallet key is not here.
A buyer connects to the sensor's own address: nothing may pass these requests on, and the marketplace's gateway doesn't.
"""
import hashlib
import hmac
import json
import os
import queue
import re
import sqlite3
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

from . import broadcast, payments, sealed, spv, transactions, web
from .documents import VERSION, Refused, _fresh, _open, _signed, reads_strangers
from .keys import Key, ORDER, public_der
from .selling import NotYet
from .store import Store

CLOSING_SIZE = 300       # bytes; a little more than the closing payment and the refund really take
MOST_READINGS = 500      # in one batch
MOST_OPEN = 200          # channels at a time
OPEN, CLOSING, CLOSED = "open", "closing", "closed"
SIGNED_LIFE = 600        # seconds; how old a buyer's signed request may be
SETTINGS = {"least_sats": 200, "most_sats": 100_000, "lasts_seconds": 86400, "close_early_seconds": 3 * 3600,
            "wait_for_block_over_sats": 10_000, "fee_per_kb": 100}
LEAST_FEE, MOST_FEE = 100, 1000  # satoshis for 1,000 bytes; under that, a refund might never get into a block
LONGEST = 30 * 86400
LOOK_AGAIN = 600         # seconds between looks for a closing payment that was sent
SEND_AGAIN = 60          # seconds between tries to send one
AT_ONCE = 8              # channels to look after at the same time, so that a slow service doesn't hold the others up
GIVE_UP = 7 * 86400      # seconds after the channel's end


def closing(terms: dict, deposit: dict, paid: int) -> transactions.Draft:
    """The payment that ends the channel when `paid` satoshis were spent. Valid at once, and for good."""
    left = deposit["sats"] - terms["close_fee"] - paid
    if type(paid) is not int or paid < 0 or left < 0:
        raise Refused("the deposit is not enough for this")
    outputs = [(paid, payments.pay_script(terms["pay_to"]))] * (paid > 0) + [(left, payments.pay_script(deposit["back_to"]))] * (left > 0)
    return transactions.Draft([_coin(terms, deposit)], outputs)


def refund(terms: dict, deposit: dict) -> transactions.Draft:
    """All of the deposit back to the buyer, once the channel's time is over. Its sequence number is the lowest there is, so a
    node that was given it early still takes the closing payment in its place."""
    return transactions.Draft([_coin(terms, deposit)], [(deposit["sats"] - terms["close_fee"], payments.pay_script(deposit["back_to"]))],
                              sequence=0, lock_time=terms["until"])


def _coin(terms: dict, deposit: dict) -> tuple[str, int, int, bytes]:
    return deposit["txid"], deposit["place"], deposit["sats"], transactions.both_script(terms["buyer_key"], terms["channel_key"])


def ask(buyer: Key, sensor_key: str, now: int) -> dict:
    return _signed(buyer, "channel-ask", {"v": VERSION, "type": "channel-ask", "buyer_key": buyer.public, "sensor_key": sensor_key, "time": now})


def deposit_document(channel_key: Key, terms: dict, txid: str, place: int, sats: int, back_to: str) -> dict:
    return _signed(channel_key, "deposit", {"v": VERSION, "type": "deposit", "buyer_key": channel_key.public, "channel": terms["id"],
                                            "txid": txid, "place": place, "sats": sats, "back_to": back_to})


def request(channel_key: Key, channel: str, what: str, now: int, **more) -> dict:
    """What a buyer signs to use its channel: "look", "buy" or "close"."""
    return _signed(channel_key, "channel-" + what, {"v": VERSION, "type": "channel-" + what, "buyer_key": channel_key.public,
                                                    "channel": channel, "time": now, **more})


class Channels:
    """The sensor's side."""

    def __init__(self, sensor: Key, secret: Key, store: Store, pay_to: str, address: str, settings: dict, file: str = ":memory:",
                 pass_on=broadcast.pass_on, prove=spv.fetch):
        self.sensor, self.store, self.pay_to, self.address = sensor, store, pay_to, address
        self.pass_on, self.prove = pass_on, prove
        self._secret = secret._private.private_numbers().private_value.to_bytes(32, "big")
        self._set_terms(settings)
        payments.pay_script(pay_to)
        self.limit = web.Limit(30, 120)     # requests that look something up or sign something for a stranger
        self.db, self.lock = sqlite3.connect(file, check_same_thread=False), threading.RLock()
        self.db.row_factory = sqlite3.Row
        with self.db:
            self.db.execute("PRAGMA synchronous = FULL")  # a signed payment must survive a power cut
            self.db.execute("""CREATE TABLE IF NOT EXISTS channels (
                id TEXT PRIMARY KEY, terms TEXT NOT NULL, deposit TEXT NOT NULL, raw TEXT NOT NULL, state TEXT NOT NULL,
                paid INTEGER NOT NULL, signature TEXT NOT NULL, after INTEGER NOT NULL DEFAULT -1, count INTEGER NOT NULL DEFAULT 0,
                proof TEXT, closing TEXT, tried INTEGER NOT NULL DEFAULT 0, settled INTEGER NOT NULL DEFAULT 0)""")

    def _set_terms(self, settings: dict) -> None:
        if not isinstance(settings, dict) or (strange := set(settings) - {"price_sats_per_reading", "only_buyers", *SETTINGS}):
            raise ValueError(f"the channel settings have something strange in them: {strange if isinstance(settings, dict) else settings}")
        self.price, self.only = settings.get("price_sats_per_reading"), settings.get("only_buyers")
        # who may buy has to be said, as a list of public keys or "anyone", so that nothing opens by accident
        if self.only != "anyone" and not (isinstance(self.only, list) and all(re.fullmatch(r"0[23][0-9a-f]{64}", str(key)) for key in self.only)):
            raise ValueError('only_buyers must list public keys, or say "anyone"')
        both = {**SETTINGS, **settings}
        self.least, self.most, self.lasts, self.early, self.before_block, per_kb = (both[name] for name in SETTINGS)
        for name, least, most in (("price_sats_per_reading", 1, 2 ** 40), ("fee_per_kb", LEAST_FEE, MOST_FEE), ("wait_for_block_over_sats", 0, 2 ** 40),
                                  ("close_early_seconds", 7200, LONGEST), ("lasts_seconds", self.early, LONGEST), ("least_sats", 1, 2 ** 40),
                                  ("most_sats", self.least, 2 ** 40)):
            if type(both.get(name)) is not int or type(least) is not int or not least <= both[name] <= most:
                raise ValueError(f"the channel setting {name} must be a whole number from {least} to {most}")
        self.close_fee = transactions.fee(CLOSING_SIZE, per_kb)
        if self.lasts < self.early + 1800:
            raise ValueError("a channel must last at least half an hour longer than close_early_seconds")
        if self.least <= self.close_fee:
            raise ValueError(f"least_sats must be more than the closing fee of {self.close_fee}")

    # --- keys and rows

    def _key(self, channel: str) -> Key:
        number = int.from_bytes(hmac.new(self._secret, b"sensora/3/channel\n" + channel.encode(), hashlib.sha512).digest(), "big")
        return Key.from_hex(f"{number % (ORDER - 1) + 1:x}")

    def _row(self, channel: str) -> sqlite3.Row:
        row = self.db.execute("SELECT * FROM channels WHERE id = ?", (channel,)).fetchone()
        if row is None:
            raise Refused("this sensor has no such channel")
        return row

    def _set(self, channel: str, **values) -> None:
        with self.db:
            self.db.execute(f"UPDATE channels SET {', '.join(name + ' = ?' for name in values)} WHERE id = ?", (*values.values(), channel))

    # --- what buyers ask

    def post(self, path: str, body: dict, now: int, caller: str = "") -> dict:
        if path in ("terms", "refund", "start"):
            return getattr(self, path)(body, now, caller)
        if path in ("look", "buy", "close"):
            with self.lock:
                answer = getattr(self, path)(*self._asked(body, path, now), now)
            if path == "close":  # answered at once, and sent beside it; `tend` goes on until it is in a block
                threading.Thread(target=self._send_closing, args=(body["channel"], now), daemon=True).start()
            return answer
        raise NotYet(404, "Not found.")

    def _allow(self, caller: str) -> None:
        """Counted only once a request is known to come from someone who may buy, so strangers can't use up the limit."""
        if not self.limit.allows(caller):
            raise NotYet(429, "Too many requests just now. Try again in a minute.")

    def _room(self) -> None:
        """Said before a deposit is sent, not after."""
        with self.lock:
            if self.db.execute("SELECT COUNT(*) FROM channels WHERE state = ?", (OPEN,)).fetchone()[0] >= MOST_OPEN:
                raise NotYet(429, "Too many open channels. Try again later.")

    def terms(self, signed_ask: dict, now: int, caller: str = "") -> dict:
        body = _open(signed_ask, "channel-ask", "buyer_key")
        _fresh(body, now, SIGNED_LIFE, "request")
        if body.get("sensor_key") != self.sensor.public:
            raise Refused("this request is for another sensor")
        if self.only != "anyone" and body["buyer_key"] not in self.only:
            raise Refused("this sensor opens channels for invited buyers only")
        self._allow(caller)
        self._room()
        channel = os.urandom(16).hex()
        return {"terms": _signed(self.sensor, "channel", {
            "v": VERSION, "type": "channel", "id": channel, "sensor_key": self.sensor.public, "address": self.address, "buyer_key": body["buyer_key"],
            "channel_key": self._key(channel).public, "pay_to": self.pay_to, "price_sats_per_reading": self.price,
            "close_fee": self.close_fee, "least_sats": self.least, "most_sats": self.most, "until": now + self.lasts,
            "close_before": now + self.lasts - self.early, "time": now})}

    def _agreed(self, body: dict, now: int) -> tuple[dict, dict]:
        terms, deposit = _open(body["terms"], "channel", "sensor_key"), _open(body["deposit"], "deposit", "buyer_key")
        if terms["sensor_key"] != self.sensor.public or self._key(terms["id"]).public != terms["channel_key"]:
            raise Refused("these terms are not from this sensor")
        if deposit["buyer_key"] != terms["buyer_key"] or deposit["channel"] != terms["id"]:
            raise Refused("this deposit is for another channel")
        if not re.fullmatch(r"[0-9a-f]{64}", deposit["txid"]) or any(type(deposit[name]) is not int for name in ("place", "sats")) \
                or not 0 <= deposit["place"] < 2 ** 32:
            raise Refused("the deposit is not in the right form")
        if not terms["least_sats"] <= deposit["sats"] <= terms["most_sats"]:
            raise Refused(f"a deposit here is {terms['least_sats']} to {terms['most_sats']} satoshis")
        payments.pay_script(deposit["back_to"])
        return terms, deposit

    def refund(self, body: dict, now: int, caller: str = "") -> dict:
        """Signed before any money moves. It can't cost the owner anything: it is valid only after the channel's end, and before
        that the sensor has closed."""
        terms, deposit = self._agreed(body, now)
        if now >= terms["time"] + 3600:
            raise Refused("these terms are too old; ask for new ones")
        self._allow(caller)
        self._room()
        return {"signature": refund(terms, deposit).sign(self._key(terms["id"]))}

    def start(self, body: dict, now: int, caller: str = "") -> dict:
        """Nothing is stored until the deposit is on the network, so an invented one takes no room."""
        terms, deposit = self._agreed(body, now)
        self._allow(caller)
        with self.lock:
            known = self.db.execute("SELECT 1 FROM channels WHERE id = ?", (terms["id"],)).fetchone()
        if known is None:
            raw = bytes.fromhex(body["raw"])
            if raw[:4] != transactions.VERSION or raw[-4:] != bytes(4):
                raise Refused("the deposit must be a version 1 transaction without a lock time")
            if transactions.txid(raw) != deposit["txid"] or len(outs := payments.outputs(raw)) <= deposit["place"] \
                    or outs[deposit["place"]] != (deposit["sats"], _coin(terms, deposit)[3]):
                raise Refused("this transaction does not hold the deposit")
            if not closing(terms, deposit, 0).signed_by(terms["buyer_key"], body["payment"]):
                raise Refused("the first closing payment is not signed by the buyer")
            if now >= terms["close_before"]:
                raise Refused("this channel's time is over")
            if self._send_within(raw, 10) != broadcast.SENT:  # both sides send it, so neither has to believe the other
                raise NotYet(402, "The deposit is not on the network yet. Try again soon.")
            with self.lock, self.db:
                self.db.execute("INSERT OR IGNORE INTO channels (id, terms, deposit, raw, state, paid, signature) VALUES (?, ?, ?, ?, ?, 0, ?)",
                                (terms["id"], json.dumps(terms), json.dumps(deposit), raw.hex(), OPEN, body["payment"]))
        with self.lock:
            return self._status(self._row(terms["id"]), now)

    def _send_within(self, raw: bytes, seconds: float) -> str:
        """A buyer waits about 15 seconds for an answer. The sending itself goes on."""
        said = queue.Queue()
        threading.Thread(target=lambda: said.put(self._send(raw)), daemon=True).start()
        try:
            return said.get(timeout=seconds)
        except queue.Empty:
            return broadcast.UNSURE

    def _asked(self, signed: dict, what: str, now: int) -> tuple[sqlite3.Row, dict]:
        body = _open(signed, "channel-" + what, "buyer_key")
        _fresh(body, now, SIGNED_LIFE, "request")
        row = self._row(body.get("channel"))
        if json.loads(row["terms"])["buyer_key"] != body["buyer_key"]:
            raise Refused("this channel belongs to another buyer")
        return row, body

    def _status(self, row: sqlite3.Row, now: int) -> dict:
        terms, deposit = json.loads(row["terms"]), json.loads(row["deposit"])
        return {"state": row["state"], "paid": row["paid"], "left": deposit["sats"] - terms["close_fee"] - row["paid"],
                "in_block": row["proof"] is not None, "close_before": terms["close_before"]}

    def look(self, row: sqlite3.Row, body: dict, now: int) -> dict:
        """How many readings are there after a time, before anyone pays for them."""
        _time(body["after"])
        return {**self._status(row, now), "readings": len(self.store.after(body["after"], MOST_READINGS))}

    def buy(self, row: sqlite3.Row, body: dict, now: int) -> dict:
        terms, deposit = json.loads(row["terms"]), json.loads(row["deposit"])
        after, count, paid = body["after"], body["count"], body["paid"]
        _time(after)
        if type(count) is not int or type(paid) is not int or not 0 < count <= MOST_READINGS:
            raise Refused(f"ask for 1 to {MOST_READINGS} readings at a time")
        again = (paid, after, count) == (row["paid"], row["after"], row["count"])  # an answer was lost: the same one once more
        if not again:
            if row["state"] != OPEN or now >= terms["close_before"]:
                raise NotYet(409, "This channel is closed. Nothing was paid.")
            if paid != row["paid"] + count * terms["price_sats_per_reading"]:
                raise NotYet(409, f"{row['paid']} satoshis were paid so far, and a reading costs {terms['price_sats_per_reading']}.")
        rows = self.store.after(after, count)
        if len(rows) < count:
            raise NotYet(409, f"Only {len(rows)} readings are there after that time.")
        if not again:
            if paid > self.before_block and row["proof"] is None:
                raise NotYet(425, "Beyond this sum, the deposit has to be in a block first. Nothing was paid. Try again later.")
            if not closing(terms, deposit, paid).signed_by(terms["buyer_key"], body["payment"]):
                raise Refused("the new closing payment is not signed by the buyer")
            self._set(row["id"], paid=paid, signature=body["payment"], after=after, count=count)
        batch = _signed(self.sensor, "batch", {
            "v": VERSION, "type": "batch", "sensor_key": self.sensor.public, "channel": row["id"], "paid": paid, "after": after,
            "readings": [{"reading": item, "salt": salt} for item, salt in rows]})
        return {"sealed": sealed.seal(terms["buyer_key"], batch)}

    def close(self, row: sqlite3.Row, body: dict, now: int) -> dict:
        """The signatures of both sides on the last payment, so that the buyer can send it too."""
        self._finish(row)
        row = self._row(row["id"])
        return {**self._status(row, now), "signatures": list(transactions.both_signatures(bytes.fromhex(row["closing"])))}

    # --- the end of a channel

    def _finish(self, row: sqlite3.Row) -> str:
        """Completes the newest closing payment. From here on nothing more can be bought."""
        if row["closing"]:
            return row["closing"]
        final = closing(json.loads(row["terms"]), json.loads(row["deposit"]), row["paid"])
        raw = final.raw([transactions.unlock_both(row["signature"], final.sign(self._key(row["id"])))]).hex()
        self._set(row["id"], state=CLOSING, closing=raw)
        return raw

    def _send(self, raw: bytes) -> str:
        try:
            return self.pass_on(raw, transactions.txid(raw))
        except Exception:
            return broadcast.UNSURE

    def _proof(self, raw: str) -> dict | None:
        try:
            return self.prove(transactions.txid(bytes.fromhex(raw)))
        except Exception:  # whatever a service says or fails to say here, a closing payment must still be sent
            return None

    def _send_closing(self, channel: str, now: int) -> str:
        with self.lock:
            row = self._row(channel)
            if row["settled"] or now < row["tried"] + (LOOK_AGAIN if row["state"] == CLOSED else SEND_AGAIN):
                return broadcast.UNSURE  # just done: nobody can have it sent again and again
            try:
                self._set(channel, tried=now)
            except sqlite3.Error as error:  # a full disk must not keep the owner from being paid
                print(f"channel {channel[:8]}: {error}", file=sys.stderr, flush=True)
        said = self._send(bytes.fromhex(row["closing"]))
        if said == broadcast.SENT:
            with self.lock:
                self._set(channel, state=CLOSED)
        return said

    def tend(self, now: int) -> None:
        """Every minute: close the channels whose time has come, send each closing payment until it is in a block, and get the
        proof that a deposit is in one. What earns money comes first."""
        with self.lock:
            rows = self.db.execute("SELECT * FROM channels WHERE settled = 0 ORDER BY state = ?, tried", (OPEN,)).fetchall()
        due = [row for row in rows if row["state"] != OPEN or now >= json.loads(row["terms"])["close_before"]]
        for some, act in ((due, self._end), ([row for row in rows if row not in due and row["proof"] is None], self._find_deposit)):
            with ThreadPoolExecutor(AT_ONCE) as pool:
                for row, done in [(row, pool.submit(act, row["id"], now)) for row in some]:
                    if error := done.exception():  # one channel's trouble must not keep the others from closing in time
                        print(f"channel {row['id'][:8]}: {type(error).__name__}: {error}", file=sys.stderr, flush=True)

    def _find_deposit(self, channel: str, now: int) -> None:
        with self.lock:
            raw = self._row(channel)["raw"]
        if found := self._proof(raw):
            with self.lock:
                self._set(channel, proof=json.dumps(found))

    def _end(self, channel: str, now: int) -> None:
        with self.lock:
            row = self._row(channel)
            try:
                raw = self._finish(row)
            except sqlite3.Error:  # a full disk, for example: get the money in all the same
                final = closing(json.loads(row["terms"]), json.loads(row["deposit"]), row["paid"])
                raw = final.raw([transactions.unlock_both(row["signature"], final.sign(self._key(channel)))]).hex()
                self._send(bytes.fromhex(raw))
                raise
        if row["tried"] and now < row["tried"] + (LOOK_AGAIN if row["state"] == CLOSED else SEND_AGAIN):
            return
        if row["tried"] and (found := self._proof(raw)):
            with self.lock:
                self._set(channel, state=CLOSED, settled=found["time"])
        elif self._send_closing(channel, now) == broadcast.REFUSED and now > json.loads(row["terms"])["until"] + GIVE_UP:
            print(f"channel {channel[:8]}: the network does not take its closing payment", file=sys.stderr, flush=True)
            with self.lock:
                self._set(channel, state=CLOSED, settled=-1)


def _time(number) -> None:
    if type(number) is not int or not -1 <= number < 2 ** 40:
        raise Refused("after must be a time in seconds")


@reads_strangers
def check_terms(signed: dict, advert: dict, buyer_key: str, most_per_reading: int, now: int) -> dict:
    """What a buyer tests before it prepares a deposit. `advert` must already be checked."""
    terms = _open(signed, "channel", "sensor_key")
    if terms["sensor_key"] != advert["sensor_key"] or terms["address"] != advert["address"]:
        raise Refused("the terms are from another sensor")
    if terms["buyer_key"] != buyer_key:
        raise Refused("the terms are for another buyer")
    if terms["pay_to"] != advert["owner"]["pay_to"]:
        raise Refused("the terms pay someone other than the sensor's owner")
    numbers = [terms[name] for name in ("price_sats_per_reading", "close_fee", "least_sats", "most_sats", "until", "close_before", "time")]
    if any(type(number) is not int or number < 1 for number in numbers) or not re.fullmatch(r"[0-9a-f]{32}", terms["id"]):
        raise Refused("the terms are not in the right form")
    if terms["price_sats_per_reading"] > most_per_reading:
        raise Refused(f"a reading costs {terms['price_sats_per_reading']} satoshis, over your limit of {most_per_reading}")
    advertised = [service["price_sats_per_reading"] for service in advert["services"] if service.get("price_sats_per_reading")]
    if advertised and terms["price_sats_per_reading"] not in advertised:
        raise Refused("the price is not the one in the sensor's advert")
    if not transactions.fee(CLOSING_SIZE, LEAST_FEE) <= terms["close_fee"] <= transactions.fee(CLOSING_SIZE, MOST_FEE):
        raise Refused("the fee for closing is too low or too high")  # the refund has the same one, and must get into a block
    if not now < terms["close_before"] < terms["until"] <= now + 31 * 86400:
        raise Refused("the channel's end is not in the right form")
    public_der(terms["channel_key"])  # refuses anything that is not a key
    payments.pay_script(terms["pay_to"])
    return terms


@reads_strangers
def open_batch(channel_key: Key, answer: dict, terms: dict, after: int, count: int, paid: int) -> list[dict]:
    """The readings of one paid batch, each with its salt, if they are what was asked for."""
    body = _open(sealed.unseal(channel_key, answer["sealed"]), "batch", "sensor_key")
    if (body["sensor_key"], body["channel"], body["paid"], body["after"]) != (terms["sensor_key"], terms["id"], paid, after):
        raise Refused("the sensor sent something else than what was paid for")
    times = [entry["reading"]["time"] for entry in body["readings"]]
    if len(times) != count or any(type(time) is not int for time in times) or any(b <= a for a, b in zip([after, *times], times)):
        raise Refused("the sensor sent other readings than the ones that were paid for")
    return body["readings"]
