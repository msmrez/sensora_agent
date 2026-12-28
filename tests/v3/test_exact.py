"""Payment by exact sum, with made-up transactions. Nothing here pays, sends or looks up a real one."""
import json
import random
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_selling import END, NOW, PRICE, START, Network, deal, no_chain, post_to, shop, shop_of, transaction  # noqa: E402, F401

from sensora_core import documents, exact, payments, selling  # noqa: E402
from sensora_core.documents import Refused  # noqa: E402
from sensora_core.keys import Key, bsv_address  # noqa: E402

COUNT = [0]


class Chain(Network):
    """Also answers what is at an address."""

    def send(self, address, *sums, memo=None, mined=False):
        COUNT[0] += 1  # two people may send the same sum: each transaction is its own
        outs = [(sats, payments.pay_script(address)) for sats in sums] + [(COUNT[0], b"\x51")]
        raw, txid = transaction(*outs, *([(0, payments.memo_script(memo))] if memo else []))
        self.known[txid] = raw
        if mined:
            self.mined.add(txid)
        return txid

    def recent(self, address):
        if self.down:
            raise payments.Unreachable
        return dict.fromkeys(self.known)


def make(shop, price=PRICE, **more):
    sensor, wallet, store, _ = shop
    chain = Chain()
    book = exact.Book(":memory:", chain.recent, chain.look_up, pause=0)
    book.limit.each = book.limit.total = 10 ** 9
    return selling.Seller(sensor, store, bsv_address(wallet.public), price, chain.look_up, book=book, **more), chain, book


def ask(seller, end=END, now=NOW):
    buyer = Key.new()
    wanted = selling.order(buyer, seller.sensor.public, START, end, True)
    return buyer, wanted, seller.quote(wanted, now)


def collect(seller, buyer, quote, now=NOW):
    return selling.collect_all(post_to(seller, now), buyer, quote, None, no_chain)


def test_a_plain_payment_of_the_sum_is_found_and_delivers(shop):
    seller, chain, _ = make(shop)
    buyer, wanted, quote = ask(seller)
    pay = selling.check_quote(quote, shop[3], wanted, 2000, NOW)
    assert 360 < pay["satoshis"] <= 360 + exact.MOST_EXTRA and pay["exact"] and "memo" not in pay
    with pytest.raises(Refused, match="402"):
        collect(seller, buyer, quote)
    chain.send(quote["pay_to"], pay["satoshis"])
    assert len(collect(seller, buyer, quote)["readings"]) == 180
    chain.down = True  # paid for once, it can be collected again, also much later
    assert len(collect(seller, buyer, quote, NOW + 90 * 86400)["readings"]) == 180


def test_only_the_exact_sum_counts(shop):
    seller, chain, _ = make(shop)
    buyer, _, quote = ask(seller)
    for sats in (quote["exact_sats"] - 1, quote["exact_sats"] + 1, quote["price_sats"], 10 ** 6):
        chain.send(quote["pay_to"], sats)
    chain.send(bsv_address(Key.new().public), quote["exact_sats"])
    with pytest.raises(Refused, match="402"):
        collect(seller, buyer, quote)


def test_many_buyers_at_once_each_get_their_own(shop):
    seller, chain, _ = make(shop)
    buyers = [ask(seller) for _ in range(300)]
    assert len({quote["exact_sats"] for _, _, quote in buyers}) == 300
    random.shuffle(buyers)
    for buyer, _, quote in buyers[:20]:
        chain.send(quote["pay_to"], quote["exact_sats"])
    for number, (buyer, _, quote) in enumerate(buyers[:40]):
        if number < 20:
            assert collect(seller, buyer, quote)
        else:
            with pytest.raises(Refused, match="402"):
                collect(seller, buyer, quote)


def test_what_was_there_before_never_counts(shop):
    seller, chain, book = make(shop)
    to = seller.pay_to
    for sats in range(361, 360 + exact.MOST_EXTRA + 1):
        chain.send(to, sats)
    buyer, _, quote = ask(seller)
    with pytest.raises(Refused, match="402"):
        collect(seller, buyer, quote)
    # also when others wait, so that the older ones are still being fetched
    for sats in range(361, 360 + exact.MOST_EXTRA + 1):
        chain.send(to, sats)
    late, _, second = ask(seller, END - 3600 * 0)
    for _ in range(60):
        book.note(to, NOW)
        book.match(to, NOW)
    assert book.paid(selling.memo(second)) is None


def test_a_payment_in_an_older_block_never_counts(shop):
    seller, chain, _ = make(shop)
    buyer, _, quote = ask(seller)
    txid = chain.send(quote["pay_to"], quote["exact_sats"])
    seller.book.look_up = lambda t: (chain.known[t], NOW - exact.BLOCK_SLACK - 1 if t == txid else False)
    with pytest.raises(Refused, match="402"):
        collect(seller, buyer, quote)


def test_one_payment_counts_once(shop):
    seller, chain, _ = make(shop)
    first, _, one = ask(seller)
    chain.send(one["pay_to"], one["exact_sats"])
    assert collect(seller, first, one)
    seen = {selling.memo(one)}
    for _ in range(50):
        buyer, _, quote = ask(seller)
        assert quote["exact_sats"] != one["exact_sats"] and selling.memo(quote) not in seen
        with pytest.raises(Refused, match="402"):
            collect(seller, buyer, quote)


def test_two_sensors_with_one_owner_share_a_book(shop):
    seller, chain, book = make(shop)
    other = selling.Seller(Key.new(), seller.store, seller.pay_to, PRICE, chain.look_up, book=book)
    given = [ask(each)[2]["exact_sats"] for _ in range(200) for each in (seller, other)]
    assert len(set(given)) == 400


def test_a_payment_with_a_memo_never_counts_by_its_sum(shop):
    seller, chain, _ = make(shop)
    buyer, _, quote = ask(seller)
    chain.send(quote["pay_to"], quote["exact_sats"], memo=payments.MEMO + "ab" * 32)
    with pytest.raises(Refused, match="402"):
        collect(seller, buyer, quote)
    txid = chain.send(quote["pay_to"], quote["exact_sats"])  # and a plain one never counts as one with a memo
    with pytest.raises(Refused, match="does not pay"):
        selling.collect_all(post_to(seller), buyer, quote, txid, no_chain)


def test_someone_else_cannot_collect(shop):
    seller, chain, _ = make(shop)
    buyer, _, quote = ask(seller)
    chain.send(quote["pay_to"], quote["exact_sats"])
    with pytest.raises(Refused, match="not signed by the buyer"):
        collect(seller, Key.new(), quote)
    thief, _, theirs = ask(seller)
    forged = {**{k: v for k, v in theirs.items() if k != "signature"}, "exact_sats": quote["exact_sats"]}
    with pytest.raises(Refused, match="signature"):
        collect(seller, thief, {**forged, "signature": theirs["signature"]})


def test_a_sum_is_given_again_only_after_its_time(shop, monkeypatch):
    monkeypatch.setattr(exact, "MOST_EXTRA", 1)
    seller, chain, _ = make(shop)
    first, _, one = ask(seller)
    with pytest.raises(selling.NotYet):  # the only sum is taken
        ask(seller)
    end = one["pay_before"] + exact.HOLD
    paid = chain.send(one["pay_to"], one["exact_sats"])  # in time, but nobody has looked yet
    seller.book.look_up = lambda t: (chain.known[t], end - 5 if t == paid else t in chain.mined)
    second, _, two = ask(seller, now=end + 1)            # the same sum, given again: what is there is noted first
    assert two["exact_sats"] == one["exact_sats"]
    with pytest.raises(Refused, match="402"):
        collect(seller, second, two, end + 1)
    assert collect(seller, first, one, end + 1)
    chain.send(two["pay_to"], two["exact_sats"])
    assert collect(seller, second, two, end + 2)


def test_other_money_that_comes_later_never_counts(shop):
    """Someone keeps a sum and waits for the owner to get it from somewhere else."""
    seller, chain, _ = make(shop)
    buyer, _, quote = ask(seller)
    end = quote["pay_before"] + exact.HOLD
    txid = chain.send(quote["pay_to"], quote["exact_sats"])
    with pytest.raises(Refused, match="402"):
        collect(seller, buyer, quote, end + 60)          # not in a block yet, so it may have come in time
    seller.book.look_up = lambda t: (chain.known[t], end + 30)
    for _ in range(3):
        with pytest.raises(Refused, match="402"):
            collect(seller, buyer, quote, end + 90)
    assert txid in chain.known


def test_a_block_time_that_a_service_has_wrong_is_asked_again(shop):
    seller, chain, _ = make(shop)
    buyer, _, quote = ask(seller)
    chain.send(quote["pay_to"], quote["exact_sats"])
    seller.book.look_up = lambda t: (chain.known[t], 1)
    with pytest.raises(Refused, match="402"):
        collect(seller, buyer, quote)
    seller.book.look_up = lambda t: (chain.known[t], NOW + 60)
    assert collect(seller, buyer, quote)


def test_silent_services_hold_nobody_up(shop):
    seller, chain, book = make(shop)
    buyer, _, quote = ask(seller)
    gate = threading.Event()
    book.recent = lambda address: gate.wait(30) and {}
    began = time.monotonic()
    waiting = [threading.Thread(target=lambda: pytest.raises(Refused, collect, seller, buyer, quote)) for _ in range(20)]
    [t.start() for t in waiting]
    [t.join() for t in waiting]
    assert time.monotonic() - began < 4
    assert sum(t.name == "look listing" for t in threading.enumerate()) == 1  # one look for all of them
    gate.set()


def test_waiting_buyers_do_not_shut_out_one_who_paid(shop):
    seller, chain, _ = make(shop)
    seller.limit.each = seller.limit.total = 0
    buyer, _, quote = ask(seller)
    chain.send(quote["pay_to"], quote["exact_sats"])
    assert collect(seller, buyer, quote)


def test_a_flood_of_small_payments_does_not_hide_a_real_one(shop):
    seller, chain, book = make(shop)
    buyer, _, quote = ask(seller)
    for _ in range(400):
        chain.send(quote["pay_to"], 1)
    chain.send(quote["pay_to"], quote["exact_sats"])
    book.recent = lambda address: {txid: sum(s for s, script in payments.outputs(raw) if script == payments.pay_script(address))
                                   for txid, raw in chain.known.items()}
    assert collect(seller, buyer, quote)


def test_an_owner_who_changes_the_address_still_delivers(shop):
    seller, chain, _ = make(shop)
    buyer, _, quote = ask(seller)
    chain.send(quote["pay_to"], quote["exact_sats"])
    seller.pay_to = bsv_address(Key.new().public)
    chain.recent, seller.book.recent = None, lambda address: dict.fromkeys(chain.known if address == quote["pay_to"] else ())
    assert collect(seller, buyer, quote)


def test_payments_that_cannot_be_read_hold_up_no_new_price(shop):
    seller, chain, book = make(shop)
    ask(seller)
    gate, look_up = threading.Event(), chain.look_up
    junk = {chain.send(seller.pay_to, 1) for _ in range(30)}
    book.look_up = lambda txid: gate.wait(20) and (None, False) if txid in junk else look_up(txid)
    began = time.monotonic()
    for _ in range(5):
        ask(seller)
        book.refresh(seller.pay_to, NOW, 0, memo="any")  # keeps a reader busy
    assert time.monotonic() - began < 3
    gate.set()


def test_a_payment_that_cannot_be_read_is_asked_for_less_and_less(shop):
    seller, chain, book = make(shop)
    ask(seller)
    txid, asked = chain.send(seller.pay_to, 5), []
    book.look_up = lambda t: asked.append(t) or (None, False)
    book.note(seller.pay_to, NOW)
    for second in range(0, 86400, 10):
        book.match(seller.pay_to, NOW + second)
    assert set(asked) == {txid} and len(asked) < 50


def test_the_sensor_looks_by_itself_while_someone_may_pay(shop):
    seller, chain, book = make(shop)
    book.look_for_all(NOW)
    assert not book.states  # nobody was given a sum, so nothing is asked
    buyer, _, quote = ask(seller)
    chain.send(quote["pay_to"], quote["exact_sats"])
    book.look_for_all(NOW + 180)  # the buyer closed the page
    end = quote["pay_before"] + exact.HOLD
    chain.recent = None
    assert collect(seller, buyer, quote, end + 9999)


def test_a_large_payment_that_arrived_is_never_called_missing(shop):
    seller, chain, _ = make(shop, 50, unconfirmed_limit=1000)
    buyer, _, quote = ask(seller)
    chain.send(quote["pay_to"], quote["exact_sats"])
    for change in (lambda: None, lambda: setattr(chain, "down", True), lambda: setattr(seller.limit, "total", 0)):
        change()
        with pytest.raises(Refused, match="425"):
            collect(seller, buyer, quote)


def test_a_dripping_service_is_cut_off(monkeypatch):
    import socket
    monkeypatch.setattr(payments, "MOST_SECONDS", 1)
    trap = socket.create_server(("127.0.0.1", 0))

    def drip():
        wire, _ = trap.accept()
        try:
            wire.sendall(b"HTTP/1.1 200 OK\r\n")
            for i in range(60):
                wire.sendall(b"X-%d: a\r\n" % i)
                time.sleep(0.2)
        except OSError:
            pass
    threading.Thread(target=drip, daemon=True).start()
    began = time.monotonic()
    with pytest.raises(payments.BROKEN):
        payments._ask(f"http://127.0.0.1:{trap.getsockname()[1]}/x")
    assert time.monotonic() - began < 3


def test_a_service_that_breaks_off_is_only_one_that_fails():
    import http.client

    def broken(url):
        raise http.client.IncompleteRead(b"")
    with pytest.raises(payments.Unreachable):
        payments.look_up("ab" * 32, broken)
    with pytest.raises(payments.Unreachable):
        payments.recent(bsv_address(Key.new().public), broken)


def test_buyer_refuses_a_wrong_sum(shop):
    seller, _, _ = make(shop)
    buyer, wanted, quote = ask(seller)
    body = {k: v for k, v in quote.items() if k != "signature"}

    def quoted(**changes):
        return documents._signed(shop[0], "quote", {**body, **changes})

    plain = selling.order(buyer, shop[0].public, START, END)
    for bad, order, reason in ((quoted(exact_sats=360 + exact.MOST_EXTRA + 1), wanted, "a few"), (quoted(exact_sats=359), wanted, "a few"),
                               (quoted(exact_sats=360), wanted, "a few"), (quoted(exact_sats="400"), wanted, "a few"), (quoted(exact_sats=True), wanted, "a few"),
                               (quote, plain, "a few"), (documents._signed(shop[0], "quote", {k: v for k, v in body.items() if k != "exact_sats"}), wanted, "cannot be paid")):
        with pytest.raises(Refused, match=reason):
            selling.check_quote(bad, shop[3], order, 5000, NOW)
    with pytest.raises(Refused, match="over the limit"):
        selling.check_quote(quote, shop[3], wanted, 360, NOW)


def test_large_sum_must_be_in_a_block(shop):
    seller, chain, _ = make(shop, 50, unconfirmed_limit=1000)
    buyer, _, quote = ask(seller)
    txid = chain.send(quote["pay_to"], quote["exact_sats"])
    with pytest.raises(Refused, match="425 Your payment has arrived"):
        collect(seller, buyer, quote)
    chain.mined.add(txid)
    assert collect(seller, buyer, quote)


def test_services_down_or_slow(shop):
    seller, chain, book = make(shop)
    chain.down = True
    with pytest.raises(selling.NotYet) as error:
        ask(seller)
    assert error.value.status == 503
    chain.down = False
    buyer, _, quote = ask(seller)
    txid = chain.send(quote["pay_to"], quote["exact_sats"])
    raw = chain.known[txid]
    chain.known[txid] = None  # listed, but not to be had yet
    for _ in range(3):
        with pytest.raises(Refused, match="402"):
            collect(seller, buyer, quote)
    chain.known[txid] = raw
    assert collect(seller, buyer, quote)


def test_nobody_can_take_every_sum(shop):
    assert exact.GIVEN_A_MINUTE * (selling.PAY_WITHIN + exact.HOLD) / 60 < exact.MOST_EXTRA
    seller, _, book = make(shop)
    book.limit = exact.web.Limit(exact.GIVEN_A_MINUTE, exact.GIVEN_A_MINUTE)
    orders = [selling.order(Key.new(), seller.sensor.public, START, END, True) for _ in range(exact.GIVEN_A_MINUTE + 1)]
    assert [shop_of(seller).post("/v3/quote", order, NOW)[0] for order in orders] == [200] * exact.GIVEN_A_MINUTE + [429]
    plain = selling.order(Key.new(), seller.sensor.public, START, END)
    assert shop_of(seller).post("/v3/quote", plain, NOW)[0] == 200  # paying with a memo still works


def test_many_threads(shop):
    seller, chain, _ = make(shop)
    given, lock = [], threading.Lock()

    def work():
        for _ in range(15):
            buyer, _, quote = ask(seller)
            chain.send(quote["pay_to"], quote["exact_sats"])
            for _ in range(200):
                try:
                    collect(seller, buyer, quote)
                    break
                except Refused:
                    pass
            else:
                raise AssertionError("never delivered")
            with lock:
                given.append(quote["exact_sats"])
    threads = [threading.Thread(target=work) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(given) == len(set(given)) == 120


def test_survives_a_restart(shop, tmp_path):
    seller, chain, _ = make(shop)
    file = str(tmp_path / "amounts.db")
    seller.book = exact.Book(file, chain.recent, chain.look_up, 0)
    buyer, _, quote = ask(seller)
    chain.send(quote["pay_to"], quote["exact_sats"])
    seller.book = exact.Book(file, chain.recent, chain.look_up, 0)
    assert collect(seller, buyer, quote)


def test_without_a_book_a_sensor_sells_with_a_memo_only(deal):
    seller, _, buyer, order, quote, _ = deal
    with pytest.raises(Refused, match="cannot be paid"):
        seller.quote(selling.order(buyer, seller.sensor.public, START, END, True), NOW)
    with pytest.raises(Refused, match="names no payment"):
        collect(seller, buyer, quote)


def test_recent_reads_both_services():
    a, b, c = "aa" * 32, "bb" * 32, "cc" * 32
    where = bsv_address(Key.new().public)

    def service(bitails, unconfirmed, confirmed):
        def ask_(url):
            answer = bitails if "bitails" in url else unconfirmed if "unconfirmed" in url else confirmed
            if isinstance(answer, Exception):
                raise answer
            return json.dumps(answer).encode()
        return ask_
    one, two, three = {"history": [{"txid": a, "outputSatoshis": 7}]}, {"result": [{"tx_hash": b}, {"tx_hash": "../x"}]}, {"result": [{"tx_hash": c}, {"tx_hash": a}]}
    assert payments.recent(where, service(one, two, three)) == {a: 7, b: None, c: None}
    assert payments.recent(where, service(OSError(), two, {"result": None})) == {b: None}
    for half in (service(OSError(), two, OSError()), service(OSError(), OSError(), three)):
        with pytest.raises(payments.Unreachable):  # half a list would make older payments look new
            payments.recent(where, half)
    assert payments.recent(where, service([], two, {"result": []})) == {b: None}
    with pytest.raises(payments.Unreachable):
        payments.recent(where, service(OSError(), OSError(), OSError()))
    with pytest.raises(ValueError):
        payments.recent("../../x", service(one, two, three))
