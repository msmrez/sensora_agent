"""Payment channels, with a made-up blockchain. Nothing here pays, sends or looks up a real transaction."""
import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from sensora_core import address, broadcast, buyer, channel, channel_buyer, documents, payments, proof, server, spv, transactions  # noqa: E402
from sensora_core.documents import Refused  # noqa: E402
from sensora_core.keys import Key, bsv_address, public_der  # noqa: E402
from sensora_core.store import Store  # noqa: E402

PRICE = 3
SETTINGS = {"price_sats_per_reading": PRICE, "only_buyers": "anyone", "wait_for_block_over_sats": 300}


def inputs(raw):
    count, at = payments._number(raw, 4)
    found = []
    for _ in range(count):
        place = raw[at:at + 32][::-1].hex(), int.from_bytes(raw[at + 32:at + 36], "little")
        size, at = payments._number(raw, at + 36)
        found.append((*place, raw[at:at + size], int.from_bytes(raw[at + size:at + size + 4], "little")))
        at += size + 4
    return found


class Chain:
    """Takes a transaction as Teranode does: its coins must be there and unspent, its lock time over and its signatures good."""

    def __init__(self, clock):
        self.clock, self.known, self.spent, self.blocks, self.down, self.lost = clock, {}, {}, set(), False, False

    def give(self, to, sats):
        raw = transactions.VERSION + b"\1" + os.urandom(36) + b"\0" + b"\xff" * 4 + b"\1" + sats.to_bytes(8, "little") + b"\x19" \
            + payments.pay_script(to) + bytes(4)
        self.known[transactions.txid(raw)] = raw

    def _good(self, raw):
        lock, coins = int.from_bytes(raw[-4:], "little"), []
        for txid, place, _, sequence in inputs(raw):
            if txid not in self.known or self.spent.get((txid, place)) not in (None, transactions.txid(raw)):
                return False
            sats, script = payments.outputs(self.known[txid])[place]
            coins.append((txid, place, sats, script))
        sequences = {item[3] for item in inputs(raw)}
        if lock and sequences != {transactions.LAST} and lock >= self.clock() - 3600:  # median time is about an hour behind
            return False
        outs = payments.outputs(raw)
        if sum(sats for sats, _ in outs) >= sum(coin[2] for coin in coins):
            return False
        draft = transactions.Draft(coins, outs, sequences.pop(), lock)
        for index, (_, _, unlock, _) in enumerate(inputs(raw)):
            script, parts, at = coins[index][3], [], 0
            while at < len(unlock):
                parts.append(unlock[at + 1:at + 1 + unlock[at]].hex())
                at += 1 + unlock[at]
            if script[0] == 0x52:
                good = parts[0] == "" and len(parts) == 3 and all(
                    draft.signed_by(key, sign, index) for key, sign in zip((script[2:35].hex(), script[36:69].hex()), parts[1:]))
            else:
                good = len(parts) == 2 and payments.pay_script(bsv_address(parts[1])) == script and draft.signed_by(parts[1], parts[0], index)
            if not good:
                return False
        return True

    def pass_on(self, raw, txid):
        if self.down:
            return broadcast.UNSURE
        if txid not in self.known:
            if not self._good(raw):
                return broadcast.REFUSED
            self.known[txid] = raw
            self.spent.update({item[:2]: txid for item in inputs(raw)})
        return broadcast.SENT

    def look_up(self, txid):
        if self.down:
            raise payments.Unreachable
        return self.known.get(txid), txid in self.blocks

    def prove(self, txid):
        if self.down:
            raise payments.Unreachable
        return {"proof": {}, "header": "", "time": int(self.clock())} if txid in self.blocks else None

    def coins(self, address_):
        script = payments.pay_script(address_)
        return [(txid, place) for txid, raw in self.known.items() for place, (_, s) in enumerate(payments.outputs(raw))
                if s == script and (txid, place) not in self.spent]

    def held(self, address_):
        return sum(payments.outputs(self.known[txid])[place][0] for txid, place in self.coins(address_))


class World:
    def __init__(self, folder, settings=SETTINGS):
        self.now, self.folder = int(time.time()), folder
        self.chain, self.store, self.settings = Chain(lambda: self.now), Store(":memory:"), settings
        self.sensor, self.owner, self.secret, self.home = Key.new(), Key.new(), Key.new(), bsv_address(Key.new().public)
        for minute in range(200, 0, -5):
            self.store.add(proof.reading(self.now - minute * 60, "pm2_5", {"pm2_5": "7.0"}))
        self.pay_to = bsv_address(self.owner.public)
        self.advert = documents.advert(self.sensor, [documents.owner_statement(self.owner, self.sensor.public, self.now)], "2001:db8:1:2::/64",
                                       address.find_modifier(public_der(self.sensor.public)), 8291, [{"kind": "pm2_5"}], self.now)
        self.url = f"http://[{self.advert['address']}]:8291"
        self.lose, self.asked = set(), []
        self.restart()
        self.buyer = self.program()

    def restart(self):
        self.channels = channel.Channels(self.sensor, self.secret, self.store, self.pay_to, self.advert["address"], self.settings,
                                         str(self.folder / "channels.db"), self.chain.pass_on, self.chain.prove)
        self.shop = server.Shop(self.sensor, self.store, self.advert, None, self.channels)

    def program(self):
        return channel_buyer.ChannelBuyer(self.folder / "buyer", self.post, lambda url: documents.check_advert(self.advert, self.now),
                                          self.chain.look_up, self.chain.pass_on, self.chain.coins, lambda: self.now)

    def post(self, url, path, body):
        assert url == self.url
        self.asked.append((path, json.loads(json.dumps(body))))
        status, answer = self.shop.post(path, json.loads(json.dumps(body)), self.now)
        if path.rsplit("/")[-1] in self.lose:
            self.lose.discard(path.rsplit("/")[-1])
            raise OSError("the answer was lost")
        if status != 200:
            raise Refused(f"the sensor answered {status}: {answer['error']}")
        return json.loads(json.dumps(answer))

    def open(self, sats=1000, **more):
        self.chain.give(self.buyer.address, sats)
        return self.buyer.open(self.url, self.home, **{"most_per_reading": 5, "most_deposit": 5000, **more})

    def on_chain(self):
        return len(self.chain.known)


@pytest.fixture()
def world(tmp_path):
    return World(tmp_path)


def test_two_transactions_for_any_number_of_readings(world):
    opened = world.open()
    assert world.on_chain() == 2  # the buyer's money, and the deposit
    assert opened["paid"] == 0 and opened["state"] == "open"
    got = [item for _ in range(10) for item in world.buyer.buy(1)] + world.buyer.buy(20)
    assert len(got) == 30 and [item["time"] for item in got] == sorted({item["time"] for item in got})
    assert world.on_chain() == 2  # thirty readings later, still nothing more
    done = world.buyer.close()
    assert world.on_chain() == 3
    assert world.chain.held(world.pay_to) == 30 * PRICE == done["paid"]
    assert world.chain.held(world.home) == opened["deposit"] - 30 * PRICE - 30 == done["back_to_you"]
    assert world.buyer.status()["channel"] is None


def test_the_buyer_disappears_and_the_owner_is_paid_in_time(world):
    world.open()
    world.buyer.buy(12)
    world.now += 86400 - 3 * 3600 - 60
    world.channels.tend(world.now)
    assert not world.chain.held(world.pay_to)
    world.now += 120
    world.restart()  # a restart loses nothing
    world.channels.tend(world.now)
    assert world.chain.held(world.pay_to) == 12 * PRICE
    world.now += 5 * 3600
    with pytest.raises(Refused, match="closed the channel already"):
        world.buyer.refund()


def test_the_sensor_disappears_and_the_buyer_gets_all_back(world):
    deposit = world.open()["deposit"]
    world.buyer.buy(12)
    raw = bytes.fromhex(world.buyer.now["refund"])
    assert world.chain.pass_on(raw, transactions.txid(raw)) == broadcast.REFUSED  # not before the channel's end
    with pytest.raises(Refused, match="the refund counts from"):
        world.buyer.refund()
    world.now += 86400 + 2 * 3600 + 1
    buyer_ = world.program()
    assert buyer_.refund()["back_to_you"] == deposit - 30 == world.chain.held(world.home)
    assert not world.chain.held(world.pay_to)


def test_the_refund_is_signed_before_any_money_moves(world):
    world.lose.add("refund")
    with pytest.raises(OSError):
        world.open()
    assert world.on_chain() == 1 and world.buyer.now is None
    honest = world.post

    def false(url, path, body):
        answer = honest(url, path, body)
        return {"signature": Key.new().sign("x", {}) + "41"} if path.endswith("refund") else answer
    world.buyer.post = false
    with pytest.raises(Refused, match="did not sign the refund"):
        world.buyer.open(world.url, world.home, 5, 5000)
    assert world.on_chain() == 1


@pytest.mark.parametrize("step", ["start", "buy", "close"])
def test_a_lost_answer_costs_nothing(world, step):
    if step == "start":
        world.lose.add(step)
        with pytest.raises(OSError):
            world.open()
        world.buyer = world.program()
        world.buyer.open(world.url, world.home, 5, 5000)
    else:
        world.open()
    first = world.buyer.buy(4)
    if step == "buy":
        world.lose.add(step)
        with pytest.raises(OSError):
            world.buyer.buy(4)
        world.buyer, paid = world.program(), 8 * PRICE
        again = world.buyer.buy(1)  # what was paid comes first
        assert len(again) == 4 and again[0]["time"] > first[-1]["time"]
        assert world.channels._row(world.buyer.now["terms"]["id"])["paid"] == paid
        first += again
    if step == "close":
        world.lose.add(step)
        with pytest.raises(OSError):
            world.buyer.close()
    if step == "buy":  # `close` first collects what was paid
        world.lose.add(step)
        with pytest.raises(OSError):
            world.buyer.buy(2)
        first += [None] * 2
    last = world.program()
    assert last.close()["readings"] == len(first)
    assert world.chain.held(world.pay_to) == len(first) * PRICE and world.on_chain() == 3


def test_the_network_is_away(world):
    world.chain.give(world.buyer.address, 1000)
    world.open_later = lambda: world.buyer.open(world.url, world.home, 5, 5000)
    coins, look = world.chain.coins, world.chain.look_up
    held = coins(world.buyer.address)
    world.buyer.coins, world.buyer.look_up = lambda a: held, lambda t: (world.chain.known[t], False)
    world.chain.down = True
    with pytest.raises(Refused, match="402"):
        world.open_later()
    with pytest.raises(Refused, match="402"):
        world.buyer.buy(1)
    with pytest.raises(Refused, match="on its way"):
        world.buyer.take_out(world.home)
    world.chain.down, world.buyer.look_up = False, look
    world.open_later()
    assert len(world.buyer.buy(2)) == 2
    world.chain.down = True
    with pytest.raises(Refused, match="not seen on the network"):
        world.buyer.close()
    world.chain.down, world.now = False, world.now + 61
    world.channels.tend(world.now)  # the sensor sends it by itself
    assert world.chain.held(world.pay_to) == 2 * PRICE
    assert world.buyer.close()["paid"] == 2 * PRICE


def signed(world, what, **more):
    mine = world.buyer
    return channel.request(mine.key, mine.now["terms"]["id"], what, world.now, **more)


def test_the_sensor_takes_no_wrong_payment(world):
    world.open()
    terms, deposit = world.buyer.now["terms"], world.buyer.now["deposit"]

    def buy(paid, count=1, signature=None, after=-1):
        return world.post(world.url, "/v3/channel/buy", signed(world, "buy", after=after, count=count, paid=paid,
                          payment=signature or channel.closing(terms, deposit, paid).sign(world.buyer.key)))
    for paid in (0, PRICE - 1, PRICE + 1, -PRICE):
        with pytest.raises(Refused, match="409|not enough"):
            buy(paid, signature=channel.closing(terms, deposit, 0).sign(world.buyer.key))
    with pytest.raises(Refused, match="not signed by the buyer"):
        buy(PRICE, signature=channel.closing(terms, deposit, 0).sign(world.buyer.key))
    with pytest.raises(Refused, match="not signed by the buyer"):
        buy(PRICE, signature=channel.closing(terms, deposit, PRICE).sign(Key.new()))
    with pytest.raises(Refused, match="not signed by the buyer"):  # pays someone else
        buy(PRICE, signature=channel.closing({**terms, "pay_to": world.home}, deposit, PRICE).sign(world.buyer.key))
    with pytest.raises(Refused, match="Only 40 readings"):
        buy(41 * PRICE, 41)
    buy(PRICE)
    buy(PRICE)  # the same once more gets the same, and costs nothing
    with pytest.raises(Refused, match="409"):
        buy(PRICE, after=world.now - 3600)  # but not other readings
    assert world.channels._row(terms["id"])["paid"] == PRICE


def test_nobody_else_can_use_a_channel(world):
    world.open()
    thief = Key.new()
    for what in ("look", "close", "buy"):
        with pytest.raises(Refused, match="another buyer"):
            world.post(world.url, f"/v3/channel/{what}", channel.request(thief, world.buyer.now["terms"]["id"], what, world.now, after=-1))
    old = signed(world, "close")
    world.now += 601
    with pytest.raises(Refused, match="out of date"):
        world.post(world.url, "/v3/channel/close", old)


def test_a_large_sum_waits_for_a_block(world):
    world.open(2000)
    world.buyer.buy(40)
    for minute in range(1, 80):
        world.store.add(proof.reading(world.now + minute, "pm2_5", {"pm2_5": "8.0"}))
    with pytest.raises(Refused, match="425"):
        world.buyer.buy(79)
    world.chain.blocks.add(world.buyer.now["deposit"]["txid"])
    world.channels.tend(world.now)
    assert len(world.buyer.buy(1)) == 79


def test_a_deposit_that_is_too_small(world):
    with pytest.raises(Refused, match="takes deposits of 200 to"):
        world.open(100)
    assert world.on_chain() == 1


def test_a_used_up_deposit_stops(world):
    left = world.open(260)["left"]
    for second in range(1, 100):
        world.store.add(proof.reading(world.now + second, "pm2_5", {"pm2_5": "8.0"}))
    assert len(world.buyer.buy(500)) == left // PRICE
    with pytest.raises(Refused, match="used up"):
        world.buyer.buy(1)
    world.buyer.close()


def test_limits_and_checks_before_opening(world):
    with pytest.raises(Refused, match="no money yet"):
        world.buyer.open(world.url, world.home, 5, 5000)
    with pytest.raises(Refused, match="over your limit of 2"):
        world.open(most_per_reading=2)
    with pytest.raises(Refused, match="over your limit of 900"):
        world.buyer.open(world.url, world.home, 5, 900)
    with pytest.raises(Refused, match="own IPv6 address"):
        world.buyer.open("http://203.0.113.5:8291", world.home, 5, 5000)
    with pytest.raises(Refused, match="your own wallet"):
        world.buyer.open(world.url, world.buyer.address, 5, 5000)
    assert world.on_chain() == 2 - 1  # only the money that was given
    assert world.buyer.take_out(world.home)["satoshis"] == world.chain.held(world.home)


def test_only_invited_buyers(tmp_path):
    world = World(tmp_path, {**SETTINGS, "only_buyers": [Key.new().public]})
    with pytest.raises(Refused, match="invited buyers only"):
        world.open()
    world.settings = {**SETTINGS, "only_buyers": [world.buyer.key.public]}
    world.restart()
    world.buyer.open(world.url, world.home, 5, 5000)


@pytest.mark.parametrize("bad", [{"only_buyers": None}, {"only_buyers": ["x"]}, {"price_sats_per_reading": 0}, {"close_early_seconds": 60},
                                 {"lasts_seconds": 3600}, {"least_sats": 10}, {"most_sats": 1.5}, {"fee_per_kb": 1}, {"fee_per_kb": "100"},
                                 {"lasts_seconds": 90 * 86400}, {"most_stas": 5}])
def test_settings_that_do_not_fit(tmp_path, bad):
    with pytest.raises((ValueError, KeyError)):
        World(tmp_path, {**SETTINGS, **bad})


def test_the_buyer_refuses_false_terms(world):
    now, key, advert = world.now, world.buyer.key, documents.check_advert(world.advert, world.now)
    good = world.channels.terms(channel.ask(key, world.sensor.public, now), now)["terms"]
    assert channel.check_terms(good, advert, key.public, 5, now)
    body = {name: value for name, value in good.items() if name != "signature"}
    for change in ({"pay_to": world.home}, {"address": "2001:db8::1"}, {"close_fee": 5000}, {"until": now + 90 * 86400}, {"buyer_key": Key.new().public},
                   {"until": good["close_before"]}, {"price_sats_per_reading": 6}, {"id": "../../x"}, {"channel_key": "02" + "0" * 64}):
        with pytest.raises(Refused):
            channel.check_terms(documents._signed(world.sensor, "channel", {**body, **change}), advert, key.public, 5, now)
    with pytest.raises(Refused, match="another sensor"):
        other = Key.new()
        channel.check_terms(documents._signed(other, "channel", {**body, "sensor_key": other.public}), advert, key.public, 5, now)


def test_a_bad_sensor_gets_one_batch_at_most(world):
    world.open()
    world.buyer.buy(2)
    honest = world.post

    def false(url, path, body):
        answer = honest(url, path, body)
        if path.endswith("buy"):
            rows = world.store.after(-1, body["count"])
            answer["sealed"] = channel.sealed.seal(world.buyer.key.public, documents._signed(world.sensor, "batch", {
                "v": 3, "type": "batch", "sensor_key": world.sensor.public, "channel": body["channel"], "paid": body["paid"],
                "after": body["after"], "readings": [{"reading": item, "salt": salt} for item, salt in rows]}))
        return answer
    world.buyer.post = false
    for _ in range(3):
        with pytest.raises(Refused, match="other readings"):
            world.buyer.buy(5)
    assert world.buyer.close()["paid"] == 7 * PRICE  # and never more


def test_the_sensor_cannot_close_with_more_than_was_signed(world):
    world.open()
    world.buyer.buy(2)
    honest = world.post

    def false(url, path, body):
        answer = honest(url, path, body)
        return {**answer, "paid": 9 * PRICE} if path.endswith("close") else answer
    world.buyer.post = false
    with pytest.raises(Refused, match="something else than what you signed"):
        world.buyer.close()


def test_a_false_deposit_opens_nothing(world):
    world.chain.give(world.buyer.address, 1000)
    honest, seen = world.post, {}

    def watch(url, path, body):
        seen[path] = body
        if path.endswith("start"):
            raise OSError
        return honest(url, path, body)
    world.buyer.post = watch
    with pytest.raises(OSError):
        world.buyer.open(world.url, world.home, 5, 5000)
    body, now = seen["/v3/channel/start"], world.now
    raw = bytes.fromhex(body["raw"])
    for change in ({"raw": (raw[:-4] + b"\1\0\0\0").hex()}, {"raw": (b"\2" + raw[1:]).hex()}, {"raw": raw.hex() + "00"}, {"raw": "00"},
                   {"payment": "00"}, {"deposit": {**body["deposit"], "sats": 5000}},
                   {"deposit": channel.deposit_document(world.buyer.key, body["terms"], body["deposit"]["txid"], 0, 999, world.home)}):
        assert world.shop.post("/v3/channel/start", {**body, **change}, now)[0] == 400
    assert not world.channels.db.execute("SELECT id FROM channels").fetchall()
    assert world.shop.post("/v3/channel/start", body, now)[0] == 200


def test_an_invented_deposit_takes_no_room(world):
    world.open()
    row = world.channels._row(world.buyer.now["terms"]["id"])
    world.channels.db.execute("DELETE FROM channels")
    world.chain.known.pop(world.buyer.now["deposit"]["txid"]), world.chain.spent.update({key: "x" for key in world.chain.spent})
    body = {"terms": world.buyer.now["terms"], "deposit": world.buyer.now["deposit"], "raw": row["raw"], "payment": world.buyer.now["first"]}
    assert world.shop.post("/v3/channel/start", body, world.now)[0] == 402
    assert not world.channels.db.execute("SELECT id FROM channels").fetchall()


def test_a_deposit_that_services_deny_is_not_forgotten(world):
    """Both turn the second sending down, and neither shows the first: the money is out, and the refund must stay at hand."""
    world.lose.add("start")
    with pytest.raises(OSError):
        world.open()
    honest, mine = world.chain.pass_on, world.program()
    mine.pass_on = lambda raw, txid: broadcast.REFUSED
    with pytest.raises(Refused, match="doesn't show the deposit yet"):
        mine.open(world.url, world.home, 5, 5000)
    coins, mine.coins = mine.coins, lambda address_: list(transactions.spent(bytes.fromhex(mine.now["raw"])))  # an old list
    with pytest.raises(Refused, match="still at this program's address"):
        mine.open(world.url, world.home, 5, 5000)
    assert mine.now is None
    world.now += 86400 + 7201
    mine.pass_on, mine.coins = honest, coins
    assert mine.refund()["back_to_you"] == world.chain.held(world.home) > 900
    with pytest.raises(Refused, match="no channel"):
        mine.refund()


def test_a_buyer_is_never_stuck_in_a_dead_channel(world):
    """The sensor closed by itself, and then it was gone for good."""
    world.open()
    world.buyer.buy(3)
    world.now += 86400 - 3 * 3600
    world.channels.tend(world.now)
    assert world.chain.held(world.pay_to) == 9
    with pytest.raises(Refused, match="Run `close`"):
        world.buyer.buy(1)
    world.now += 6 * 3600
    with pytest.raises(Refused, match="closed the channel already"):
        world.buyer.refund()
    assert world.buyer.now is None


def test_a_closing_payment_with_false_signatures_is_not_kept(world):
    world.open()
    world.buyer.buy(3)
    honest = world.post

    def false(url, path, body):
        answer = honest(url, path, body)
        if path.endswith("close"):
            answer["signatures"][1] = channel.closing(world.buyer.now["terms"], world.buyer.now["deposit"], 9).sign(Key.new())
        return answer
    world.buyer.post = false
    with pytest.raises(Refused, match="something else than what you signed"):
        world.buyer.close()
    world.buyer.post = honest
    assert world.buyer.close()["paid"] == 9


def test_the_owner_is_paid_whatever_one_service_does(world):
    world.open()
    world.buyer.buy(3)
    world.now += 86400 - 3 * 3600

    def strange(txid):
        raise RecursionError
    world.channels.prove = strange
    world.channels.tend(world.now)
    assert world.chain.held(world.pay_to) == 9


def test_a_full_disk_at_the_end(world):
    world.open()
    world.buyer.buy(3)
    world.now += 86400 - 3 * 3600
    world.channels.db.execute("PRAGMA query_only = ON")
    world.channels.tend(world.now)
    assert world.chain.held(world.pay_to) == 9


def test_a_disk_that_fills_up_after_a_failed_send(world):
    world.open()
    world.buyer.buy(3)
    world.now, world.chain.down = world.now + 86400 - 3 * 3600, True
    world.channels.tend(world.now)
    world.chain.down, world.now = False, world.now + 120
    world.channels.db.execute("PRAGMA query_only = ON")
    world.channels.tend(world.now)
    assert world.chain.held(world.pay_to) == 9


def test_one_unsure_refund_does_not_hold_up_another(world):
    world.open()
    kept = {**world.buyer.now, "terms": {**world.buyer.now["terms"], "id": "0" * 32}, "refund": "00" * 60}
    (world.folder / "buyer" / f"channel-{'0' * 32}.json").write_text(json.dumps(kept))
    world.buyer._put_away()
    world.now += 86400 + 7201
    honest = world.chain.pass_on
    world.buyer.pass_on = lambda raw, txid: broadcast.UNSURE if raw == bytes(60) else honest(raw, txid)
    assert world.buyer.refund()["back_to_you"] > 900


def test_old_terms_send_no_deposit(world):
    world.chain.give(world.buyer.address, 1000)
    honest, world.buyer.pass_on = world.buyer.pass_on, lambda raw, txid: broadcast.UNSURE
    world.chain.down = False
    world.channels.pass_on = world.buyer.pass_on
    with pytest.raises(Refused, match="402"):
        world.buyer.open(world.url, world.home, 5, 5000)
    world.now += 86400
    world.buyer.pass_on = honest
    with pytest.raises(Refused, match="ran out before the deposit went out"):
        world.buyer.open(world.url, world.home, 5, 5000)
    assert world.on_chain() == 1 and world.buyer.now is None


def test_a_sensor_that_was_off_for_long_still_tries(world):
    world.open()
    world.buyer.buy(3)
    world.now += 30 * 86400
    world.channels.tend(world.now)
    assert world.chain.held(world.pay_to) == 9


def test_closing_again_and_again_sends_once(world):
    world.open()
    sent, honest = [], world.chain.pass_on
    world.channels.pass_on = lambda raw, txid: sent.append(txid) or honest(raw, txid)
    for _ in range(50):
        world.post(world.url, "/v3/channel/close", signed(world, "close"))
    for thread in threading.enumerate():
        if thread is not threading.current_thread() and thread.name.startswith("Thread"):
            thread.join(2)
    assert len(sent) == 1


def test_the_end_of_a_channel_in_the_books(world):
    world.open()
    world.buyer.buy(3)
    world.now += 86400 - 3 * 3600
    world.channels.tend(world.now)
    row = world.channels._row(world.buyer.now["terms"]["id"])
    world.chain.blocks.add(transactions.txid(bytes.fromhex(row["closing"])))
    world.now += 700
    world.channels.tend(world.now)
    assert world.channels._row(row["id"])["settled"] == world.now


def test_a_full_sensor_says_so_before_the_deposit(world, monkeypatch):
    monkeypatch.setattr(channel, "MOST_OPEN", 0)
    with pytest.raises(Refused, match="Too many open channels"):
        world.open()
    assert world.on_chain() == 1


def test_strangers_do_not_use_up_the_limit(tmp_path):
    world = World(tmp_path)
    world.settings = {**SETTINGS, "only_buyers": [world.buyer.key.public]}
    world.restart()
    for n in range(300):
        assert world.shop.post("/v3/channel/terms", channel.ask(Key.new(), world.sensor.public, world.now) if n < 20 else {}, world.now, f"c{n}")[0] == 400
    world.open()


def test_small_coins_are_left_alone(world):
    for _ in range(60):
        world.chain.give(world.buyer.address, 1)
    assert world.open(1000)["deposit"] > 950


def test_a_closing_payment_pays_for_no_order(world):
    """Else 30 readings bought by channel would also pay for an exact-sum order of that sum."""
    world.open()
    world.buyer.buy(30)
    world.buyer.close()
    raw = next(raw for raw in world.chain.known.values() if payments.outputs(raw)[0][1] == payments.pay_script(world.pay_to))
    assert payments.outputs(raw)[0][0] == 90 and payments.plain_sums(raw, world.pay_to) == set()
    plain = transactions.spend_all(Key.new(), [("ab" * 32, 0, 500)], [(90, payments.pay_script(world.pay_to))])
    assert payments.plain_sums(plain, world.pay_to) == {90}


def test_a_sensor_without_channel_settings_ends_the_open_ones(tmp_path):
    from sensora_core.__main__ import Sensor
    (tmp_path / "s").mkdir()
    key, owner, now = Key.load_or_create(tmp_path / "s" / "sensor.key"), Key.new(), int(time.time())
    (tmp_path / "owner.json").write_text(json.dumps(documents.owner_statement(owner, key.public, now)))
    settings = {"owner_statement": str(tmp_path / "owner.json"), "prefix": "2001:db8::/64", "port": 0, "every_seconds": 300, "source": {"simulated": True}}

    def start(**more):
        (tmp_path / "c.json").write_text(json.dumps({**settings, **more}))
        sensor = Sensor(tmp_path / "c.json", tmp_path / "s", "127.0.0.1")
        sensor.web.server_close()
        return sensor.shop.channels
    assert start() is None
    assert start(channel={"price_sats_per_reading": 1, "only_buyers": "anyone"}).only == "anyone"
    assert start().only == []  # nobody new, and `tend` goes on
    with pytest.raises(ValueError, match="same as"):
        start(channel={"price_sats_per_reading": 1, "only_buyers": "anyone"}, price_sats_per_reading=2)


def test_nothing_is_open_unless_the_settings_say_so(world):
    shop = server.Shop(world.sensor, world.store, world.advert)
    assert shop.post("/v3/channel/terms", {}, world.now) == (404, {"error": "This sensor has no payment channels."})
    assert world.shop.post("/v3/channel/other", {}, world.now)[0] == 404
    assert world.shop.post("/v3/quote", {}, world.now)[0] == 404  # a channel does not switch other selling on
    for path in ("terms", "refund", "start", "look", "buy", "close"):
        for body in ({}, [], None, "x", {"terms": 1, "deposit": 2}, {"type": "channel-" + path, "v": 3}):
            assert world.shop.post(f"/v3/channel/{path}", body, world.now)[0] == 400


def test_two_buyers_at_once(world):
    others = [channel_buyer.ChannelBuyer(world.folder / f"b{n}", world.buyer.post, world.buyer.check, world.chain.look_up, world.chain.pass_on,
                                         world.chain.coins, lambda: world.now) for n in range(6)]
    for one in others:
        world.chain.give(one.address, 1000)
    failed = []

    def act(one):
        try:
            one.open(world.url, world.home, 5, 5000)
            for _ in range(8):
                one.buy(3)
            one.close()
        except Exception as error:
            failed.append(error)
    threads = [threading.Thread(target=act, args=(one,)) for one in others]
    [thread.start() for thread in threads]
    [thread.join() for thread in threads]
    assert not failed and world.chain.held(world.pay_to) == 6 * 24 * PRICE


def test_every_closing_payment_is_smaller_than_its_fee_counts(world):
    world.open()
    world.buyer.buy(3)
    raw = world.buyer._closing(world.buyer._ask("close"))
    assert len(raw) <= channel.CLOSING_SIZE >= len(bytes.fromhex(world.buyer.now["refund"]))


# --- the proof that a transaction is in a block

HEADER = "0000002a87504a32f004c21443667e2e0b2637bd53e36ec027cc7d0e00000000000000007e2aa73f8ada7b2035866d03977555010b5cdb7f5898cd9a21232966e32c2762d36d4268a4991318ec3c2c99"
OLD = {"version": 536870912, "previousblockhash": "00000000000000000012ce7f4bbce3346ac438ab7fdcb6fa5440db9857856a7f", "time": 1553501874,
       "merkleroot": "95a920b1002bed05379a0d2650bb13eb216138f28ee80172f4cf21048528dc60", "bits": "180978d5", "nonce": 2482491775}
OLD_TX = "c1d32f28baa27a376ba977f6a8de6ce0a87041157cef0274b20bfda2b0d8df96"
OLD_PROOF = {"index": 0, "txOrId": OLD_TX, "target": "0000000000000000091216c46973d82db057a6f9911352892b7769ed517681c3",
             "nodes": ["7e0ba1980522125f1f40d19a249ab3ae036001b991776813d25aebe08e8b8a50", "1e3a5a8946e0caf07006f6c4f76773d7e474d4f240a276844f866bd09820adb3"]}


def test_a_real_proof_from_the_blockchain():
    header = spv._header(OLD)
    assert spv.check(OLD_TX, OLD_PROOF, header) == 1553501874
    for change in ({"index": 1}, {"index": 4}, {"nodes": OLD_PROOF["nodes"][:1]}, {"nodes": []}, {"target": "0" * 64}, {"index": "0"}):
        with pytest.raises(Refused):
            spv.check(OLD_TX, {**OLD_PROOF, **change}, header)
    with pytest.raises(Refused):
        spv.check(OLD_TX, OLD_PROOF, HEADER)  # another real block
    with pytest.raises(Refused):
        spv.check("00" * 32, OLD_PROOF, header)


def test_a_header_without_work_counts_for_nothing():
    txid = "ab" * 32
    easy = (1).to_bytes(4, "little") + bytes(32) + bytes.fromhex(txid)[::-1] + (1).to_bytes(4, "little") + bytes.fromhex("207fffff")[::-1] + bytes(4)
    with pytest.raises(Refused, match="not enough work"):
        spv.check(txid, {"index": 0, "nodes": []}, easy.hex())


def test_the_proof_is_fetched_from_either_service():
    def service(answers):
        def ask(url):
            answer = answers.get(url.split("/")[2] + ("/h" if "header" in url else "/p"))
            if isinstance(answer, Exception):
                raise answer
            return None if answer is None else json.dumps(answer).encode()
        return ask
    good = {"api.whatsonchain.com/p": [OLD_PROOF], "api.whatsonchain.com/h": OLD}
    assert spv.fetch(OLD_TX, service(good))["time"] == 1553501874
    assert spv.fetch(OLD_TX, service({**good, "api.bitails.io/p": OSError()}))["time"] == 1553501874
    assert spv.fetch(OLD_TX, service({"api.bitails.io/p": OLD_PROOF, "api.bitails.io/h": {"header": spv._header(OLD)}}))["time"] == 1553501874
    assert spv.fetch(OLD_TX, service({})) is None
    with pytest.raises(payments.Unreachable):
        spv.fetch(OLD_TX, service({"api.bitails.io/p": {**OLD_PROOF, "index": 1}, "api.bitails.io/h": {"header": spv._header(OLD)}}))


def test_over_the_web(tmp_path):
    """The real programs, on this computer: the web server, the buyer's checks and its command line parts."""
    world = World(tmp_path)
    web = server.make_server("127.0.0.1", 0, world.shop)
    threading.Thread(target=web.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{web.server_address[1]}"
    mine = channel_buyer.ChannelBuyer(tmp_path / "web", buyer.post, buyer.check_advert, world.chain.look_up, world.chain.pass_on, world.chain.coins)
    world.chain.give(mine.address, 1000)
    mine.open(url, world.home, 5, 5000, here=True)
    assert len(mine.buy(12)) == 12 and len(mine.buy(1)) == 1
    assert mine.close()["paid"] == 13 * PRICE
    web.shutdown()
