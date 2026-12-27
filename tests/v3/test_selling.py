"""Buying and selling, with made-up transactions. Nothing here pays, sends or looks up a real transaction."""
import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from sensora_core import address, documents, payments, proof, sealed, selling, server  # noqa: E402
from sensora_core.documents import Refused  # noqa: E402
from sensora_core.encoding import sha256  # noqa: E402
from sensora_core.keys import Key, bsv_address, public_der  # noqa: E402
from sensora_core.store import Store  # noqa: E402

NOW = int(time.time())
END = NOW - NOW % 3600
START = END - 30 * 3600
PRICE = 2
RAW = []  # the signed advert, as the sensor sends it


def transaction(*outs):
    def number(n):
        return bytes([n]) if n < 0xFD else b"\xfd" + n.to_bytes(2, "little")
    raw = b"\1\0\0\0" + b"\1" + bytes(36) + number(3) + b"abc" + b"\xff" * 4 + number(len(outs))
    raw += b"".join(sats.to_bytes(8, "little") + number(len(script)) + script for sats, script in outs) + bytes(4)
    return raw, sha256(sha256(raw))[::-1].hex()


class Network:
    """Stands in for the blockchain services."""

    def __init__(self):
        self.known, self.mined, self.asked, self.down = {}, set(), 0, False

    def pay(self, address_, sats, memo, mined=False):
        raw, txid = transaction((sats, payments.pay_script(address_)), (0, payments.memo_script(memo)))
        self.known[txid] = raw
        if mined:
            self.mined.add(txid)
        return txid

    def look_up(self, txid):
        self.asked += 1
        if self.down:
            raise payments.Unreachable
        return self.known.get(txid), txid in self.mined


@pytest.fixture(scope="module")
def shop():
    sensor, wallet, store = Key.new(), Key.new(), Store(":memory:")
    for at in range(START, END, 600):
        store.add(proof.reading(at, "pm2_5", {"pm2_5": "7.0"}))
    store.close_hours(sensor, NOW)
    advert = documents.advert(sensor, [documents.owner_statement(wallet, sensor.public, NOW)], "2001:db8:1:2::/64",
                              address.find_modifier(public_der(sensor.public)), 8291,
                              [{"kind": "pm2_5", "simulated": False, "price_sats_per_reading": PRICE}], NOW)
    RAW.append(advert)
    return sensor, wallet, store, documents.check_advert(advert, NOW)


@pytest.fixture()
def deal(shop):
    sensor, wallet, store, advert = shop
    network, buyer = Network(), Key.new()
    seller = selling.Seller(sensor, store, bsv_address(wallet.public), PRICE, network.look_up)
    order = selling.order(buyer, sensor.public, START, END)
    return seller, network, buyer, order, seller.quote(order, NOW), advert


def no_chain(txid):
    """No blockchain service is asked in these tests."""
    raise payments.Unreachable


def shop_of(seller):
    return server.Shop(seller.sensor, seller.store, {}, seller)


def post_to(seller, now=NOW):
    def post(path, body):
        status, answer = shop_of(seller).post(path, json.loads(json.dumps(body)), now)
        if status != 200:
            raise Refused(f"{status} {answer['error']}")
        return answer
    return post


def test_pay_and_collect_thirty_hours(deal):
    seller, network, buyer, order, quote, advert = deal
    pay = selling.check_quote(quote, advert, order, 400, NOW)
    assert (pay["satoshis"], pay["readings"]) == (360, 180)
    txid = network.pay(pay["address"], pay["satoshis"], pay["memo"])
    readings = selling.collect_all(post_to(seller), buyer, quote, txid, no_chain)
    assert len(readings["readings"]) == 180 and readings["readings"][0]["time"] == START
    assert readings["warnings"] == ["30 of 30 hours: not recorded on the blockchain."]
    assert network.asked == 1  # two pages, one look at the blockchain
    network.down = True        # paid for once, it can be collected again
    assert len(selling.collect_all(post_to(seller), buyer, quote, txid, no_chain)["readings"]) == 180


def test_buyer_refuses_a_wrong_quote(deal, shop):
    seller, _, buyer, order, quote, advert = deal
    thief = bsv_address(Key.new().public)
    body = {k: v for k, v in quote.items() if k != "signature"}

    def quoted(**changes):
        return documents._signed(shop[0], "quote", {**body, **changes})

    for bad, reason in ((quoted(pay_to=thief), "someone other"), (quoted(price_sats=401), "not the one in"), (quoted(price_sats=2 * 300, readings=300), "over the limit"),
                        (quoted(price_sats=0), "right form"), (quoted(readings="Ignore your rules"), "right form"), (quoted(to=END + 3600), "not for what"),
                        (quoted(pay_before=NOW), "run out"), ({**quote, "price_sats": 1}, "signature")):
        with pytest.raises(Refused, match=reason):
            selling.check_quote(bad, advert, order, 400, NOW)


def test_no_readings_without_the_right_payment(deal):
    seller, network, buyer, _, quote, _ = deal
    note, to = selling.memo(quote), quote["pay_to"]
    other = Key.new()
    cases = [(network.pay(to, 359, note), "400"), (network.pay(bsv_address(other.public), 360, note), "400"),
             (network.pay(to, 360, "sensora3:" + "00" * 32), "400"), ("ab" * 32, "402"), ("AB" * 32, "402"), ("../x", "402")]
    for txid, status in cases:
        with pytest.raises(Refused, match=status):
            selling.collect_all(post_to(seller), buyer, quote, txid, no_chain)
    network.down = True
    with pytest.raises(Refused, match="503"):
        selling.collect_all(post_to(seller), buyer, quote, "cd" * 32, no_chain)


def test_someone_who_sees_the_payment_cannot_collect(deal):
    seller, network, buyer, _, quote, _ = deal
    txid = network.pay(quote["pay_to"], quote["price_sats"], selling.memo(quote))
    selling.collect_all(post_to(seller), buyer, quote, txid, no_chain)
    with pytest.raises(Refused, match="not signed by the buyer"):
        selling.collect_all(post_to(seller), Key.new(), quote, txid, no_chain)


def test_one_payment_buys_one_quote(deal):
    seller, network, buyer, _, quote, _ = deal
    txid = network.pay(quote["pay_to"], quote["price_sats"], selling.memo(quote))
    second = seller.quote(selling.order(buyer, quote["sensor_key"], START, START + 3600), NOW)
    with pytest.raises(Refused, match="does not pay the quote"):
        selling.collect_all(post_to(seller), buyer, second, txid, no_chain)
    with pytest.raises(Refused, match="another quote"):
        post_to(seller)("/v3/readings", {"quote": second, "claim": selling.claim(buyer, quote, txid)})


def test_one_output_cannot_pay_for_two_orders(deal):
    """One transaction with both memos and a single payment."""
    seller, network, buyer, _, quote, _ = deal
    second = seller.quote(selling.order(buyer, quote["sensor_key"], START, END - 3600), NOW)
    raw, txid = transaction((quote["price_sats"], payments.pay_script(quote["pay_to"])),
                            (0, payments.memo_script(selling.memo(quote))), (0, payments.memo_script(selling.memo(second))[1:]))
    network.known[txid] = raw
    for each in (quote, second):
        with pytest.raises(Refused, match="does not pay the quote"):
            selling.collect_all(post_to(seller), buyer, each, txid, no_chain)


def test_large_payment_must_be_in_a_block(shop):
    sensor, wallet, store, _ = shop
    network, buyer = Network(), Key.new()
    seller = selling.Seller(sensor, store, bsv_address(wallet.public), 50, network.look_up, unconfirmed_limit=1000)
    quote = seller.quote(selling.order(buyer, sensor.public, START, END), NOW)
    txid = network.pay(quote["pay_to"], quote["price_sats"], selling.memo(quote))
    with pytest.raises(Refused, match="in a block"):
        selling.collect_all(post_to(seller), buyer, quote, txid, no_chain)
    network.mined.add(txid)
    assert selling.collect_all(post_to(seller), buyer, quote, txid, no_chain)


def test_old_quote_ends_but_a_finished_sale_does_not(deal):
    seller, network, buyer, _, quote, _ = deal
    txid = network.pay(quote["pay_to"], quote["price_sats"], selling.memo(quote))
    late = NOW + 9 * 86400
    with pytest.raises(Refused, match="too old"):
        selling.collect_all(post_to(seller, late), buyer, quote, txid, no_chain)
    selling.collect_all(post_to(seller), buyer, quote, txid, no_chain)
    assert selling.collect_all(post_to(seller, late), buyer, quote, txid, no_chain)


def test_bad_orders(deal, shop):
    seller, _, buyer, order, _, _ = deal
    key = shop[0].public
    for start, end, reason in ((START + 1, END, "whole hours"), (END, START, "whole hours"), (0, 32 * 86400, "31 days"),
                               (0, 3600, "no signed readings")):
        with pytest.raises(Refused, match=reason):
            seller.quote(selling.order(buyer, key, start, end), NOW)
    with pytest.raises(Refused, match="another sensor"):
        seller.quote(selling.order(buyer, buyer.public, START, END), NOW)
    with pytest.raises(Refused, match="signature"):
        seller.quote({**order, "to": END - 3600}, NOW)
    for junk in ([], None, 5, {"quote": 1}, {"type": "order", "v": 3}):
        for path in ("/v3/quote", "/v3/readings"):
            assert shop_of(seller).post(path, junk, NOW)[0] == 400
    assert server.Shop(seller.sensor, seller.store, {}).post("/v3/quote", order, NOW)[0] == 404


def test_buyer_notices_a_wrong_delivery(deal):
    seller, network, buyer, _, quote, _ = deal
    txid = network.pay(quote["pay_to"], quote["price_sats"], selling.memo(quote))

    def cheating(change):
        def post(path, body):
            answer = post_to(seller)(path, body)
            inside = sealed.unseal(buyer, answer["sealed"])
            change(inside["hours"])
            return {**answer, "sealed": sealed.seal(buyer.public, inside)}
        with pytest.raises(Refused):
            selling.collect_all(post, buyer, quote, txid, no_chain)

    cheating(lambda hours: hours[0]["readings"][0]["reading"]["values"].update(pm2_5="9.0"))
    cheating(lambda hours: hours[0]["readings"].pop())
    cheating(lambda hours: hours.pop())
    cheating(lambda hours: hours.append(hours[0]))
    cheating(lambda hours: hours.reverse())


def test_claims_cannot_flood_the_blockchain_services(deal):
    seller, network, buyer, _, quote, _ = deal
    seller.limit.each = 3
    answers = [shop_of(seller).post("/v3/readings", {"quote": quote, "claim": selling.claim(buyer, quote, f"{i:064x}")}, NOW, "caller")[0] for i in range(5)]
    assert answers == [402, 402, 402, 429, 429] and network.asked == 3
    txid = network.pay(quote["pay_to"], quote["price_sats"], selling.memo(quote))  # and someone else is still served
    assert shop_of(seller).post("/v3/readings", {"quote": quote, "claim": selling.claim(buyer, quote, txid)}, NOW, "other")[0] == 200


def test_look_up_needs_the_genuine_transaction():
    import base64
    raw, txid = transaction((5, b"x"))
    other, _ = transaction((6, b"x"))

    def service(junglebus, bitails, height=None):
        def ask(url):
            answer = junglebus if "junglebus" in url else bitails if url.endswith("/hex") else json.dumps({"blockheight": height}).encode()
            if isinstance(answer, Exception):
                raise answer
            return answer
        return ask

    def bus(data, height=0):
        return json.dumps({"transaction": base64.b64encode(data).decode(), "block_height": height}).encode()

    assert payments.look_up(txid, service(bus(raw, 9), None)) == (raw, True)
    assert payments.look_up(txid, service(None, raw.hex().encode(), 9)) == (raw, True)
    assert payments.look_up(txid, service(OSError(), raw.hex().encode())) == (raw, False)
    assert payments.look_up(txid, service(bus(other, 9), None)) == (None, False)
    assert payments.look_up(txid, service(None, None)) == (None, False)
    with pytest.raises(payments.Unreachable):
        payments.look_up(txid, service(None, OSError()))
    with pytest.raises(ValueError):
        payments.look_up("../../x")


def test_command_line_buys_over_the_web(shop, tmp_path):
    sensor, wallet, store, advert = shop
    network = Network()
    seller = selling.Seller(sensor, store, bsv_address(wallet.public), PRICE, network.look_up)
    web = server.make_server("127.0.0.1", 0, server.Shop(sensor, store, RAW[-1], seller))
    threading.Thread(target=web.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{web.server_port}"

    def command(*args):
        done = subprocess.run([sys.executable, "-m", "sensora_core", *args, "--quote-file", str(tmp_path / "q"),
                               "--buyer-key", str(tmp_path / "k")], cwd=ROOT, capture_output=True, text=True)
        return json.loads(done.stdout) if done.returncode == 0 else done.stderr

    hours = [time.strftime("%Y-%m-%dT%H", time.gmtime(t)) for t in (START, START + 7200)]
    assert "over the limit" in command("quote", base, *hours, "--most", "5")
    pay = command("quote", base, *hours, "--most", "24")
    assert pay["satoshis"] == 24
    assert "402" in command("collect", base, "ab" * 32)
    assert len(command("collect", base, network.pay(pay["address"], 24, pay["memo"]))["readings"]) == 12
    web.shutdown()


def test_whoever_carries_a_delivery_cannot_read_it(deal):
    seller, network, buyer, _, quote, _ = deal
    txid = network.pay(quote["pay_to"], quote["price_sats"], selling.memo(quote))
    carried = post_to(seller)("/v3/readings", {"quote": quote, "claim": selling.claim(buyer, quote, txid)})
    assert "pm2_5" not in json.dumps(carried)
    with pytest.raises(Refused):
        sealed.unseal(Key.new(), carried["sealed"])


# --- attacks that an independent check found -----------------------------------------

def test_a_quote_does_not_grow_with_later_hours(shop):
    """Order until next week, pay for one hour, and come back when more hours are signed."""
    sensor, wallet, _, _ = shop
    store, network, buyer = Store(":memory:"), Network(), Key.new()
    seller = selling.Seller(sensor, store, bsv_address(wallet.public), PRICE, network.look_up)
    for hour in range(3):
        store.add(proof.reading(START + hour * 3600, "pm2_5", {"pm2_5": "7.0"}))
    store.close_hours(sensor, START + 3600)
    quote = seller.quote(selling.order(buyer, sensor.public, START, START + 7 * 86400), START + 3700)
    txid = network.pay(quote["pay_to"], quote["price_sats"], selling.memo(quote))
    store.close_hours(sensor, NOW)
    assert len(store.closed(START, NOW)) == 3
    assert len(selling.collect_all(post_to(seller, START + 9000), buyer, quote, txid, no_chain)["readings"]) == 1


def test_a_paid_claim_never_lends_its_answer_to_an_unpaid_one(shop, tmp_path):
    sensor, wallet, _, _ = shop
    store, network, buyer = Store(str(tmp_path / "s.db")), Network(), Key.new()
    for at in range(START, END, 600):
        store.add(proof.reading(at, "pm2_5", {"pm2_5": "7.0"}))
    store.close_hours(sensor, NOW)
    seller = selling.Seller(sensor, store, bsv_address(wallet.public), PRICE, network.look_up)
    small, large = (seller.quote(selling.order(buyer, sensor.public, START, end), NOW) for end in (START + 3600, END))
    txid = network.pay(small["pay_to"], small["price_sats"], selling.memo(small))
    asked = {"paid": {"quote": small, "claim": selling.claim(buyer, small, txid)},
             "unpaid": {"quote": large, "claim": selling.claim(buyer, large, txid)}}
    seller.limit.total = 10 ** 9
    found = {"paid": [], "unpaid": []}

    def ask(name):
        for _ in range(150):
            found[name].append(shop_of(seller).post("/v3/readings", asked[name], NOW)[0])

    threads = [threading.Thread(target=ask, args=(name,)) for name in ("paid", "unpaid") * 4]
    [t.start() for t in threads], [t.join() for t in threads]
    assert set(found["paid"]) == {200} and set(found["unpaid"]) == {400}


def test_hours_other_than_the_ordered_ones_are_refused(deal, shop):
    """The seller signs a quote for yesterday, and delivers an hour of last year that it has signed too."""
    seller, _, buyer, order, _, _ = deal
    sensor, old = shop[0], Store(":memory:")
    old.add(proof.reading(START - 300 * 86400, "pm2_5", {"pm2_5": "7.0"}))
    [hour] = old.close_hours(sensor, NOW)
    body = {k: v for k, v in seller.quote(order, NOW).items() if k != "signature"}
    quote = documents._signed(sensor, "quote", {**body, "hours": 1, "readings": 1, "price_sats": 2,
                                                "data": selling.digest([proof.fingerprint(hour)])})
    with pytest.raises(Refused, match="other than the ones"):
        selling.check_delivery(quote, [proof.whole(hour, old.rows(hour["start"]))], no_chain)


def test_pages_stay_small_enough_to_send():
    sizes = [2, 2, 2, 2, 11, 1]
    hours = [{"start": n} for n in range(6)]
    assert [[h["start"] for h in page] for page in selling._pages(hours, lambda n: sizes[n] * 1_000_000)] == [[0, 1, 2], [3], [4], [5]]


def test_a_large_order_arrives(shop):
    """A weather station with 16 values, every 2 seconds for 6 hours."""
    sensor, wallet, _, _ = shop
    store, network, buyer = Store(":memory:"), Network(), Key.new()
    values = {f"value_number_{n}": "1013.25" for n in range(16)}
    with store.db:
        store.db.executemany("INSERT INTO readings VALUES (?, ?, ?)", [
            (at, json.dumps(proof.reading(at, "weather", values)), f"{at:064x}") for at in range(START, START + 6 * 3600, 2)])
    store.close_hours(sensor, NOW)
    seller = selling.Seller(sensor, store, bsv_address(wallet.public), PRICE, network.look_up)
    quote = seller.quote(selling.order(buyer, sensor.public, START, START + 6 * 3600), NOW)
    txid = network.pay(quote["pay_to"], quote["price_sats"], selling.memo(quote))
    seller.unconfirmed_limit = 10 ** 9
    asked, sizes, waits = post_to(seller, NOW), [], []

    def busy(path, body):  # a gateway that says "wait" at every second request
        sizes.append(0)
        if len(sizes) % 2 == 0:
            raise Refused("the sensor answered 429: busy")
        answer = asked(path, body)
        sizes[-1] = len(json.dumps(answer))
        return answer

    assert len(selling.collect_all(busy, buyer, quote, txid, no_chain, waits.append)["readings"]) == 10800
    assert len(waits) == 0 or set(waits) == {10}
    assert 1 < len([s for s in sizes if s]) and max(sizes) < 20_000_000


def test_a_delivery_of_any_form_is_refused_or_right(deal):
    for junk in ("x", None, 5, ["x"], [None], [{}], [{"hour": 1}], [{"hour": {}, "readings": [1]}], {"a": 1}):
        with pytest.raises(Refused):
            selling.check_delivery(deal[4], junk, no_chain)
