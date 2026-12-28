"""What the services that take transactions can say, and what we make of it. Nothing is sent."""
import pytest

from sensora_core import broadcast, payments


@pytest.mark.parametrize("bitails, arc, found, result", [
    ((200, {"txid": "T"}), None, None, "sent"),
    ((200, {"txid": "other"}), (200, {"txid": "T", "txStatus": "SEEN_ON_NETWORK"}), None, "sent"),
    ((200, {"error": {"code": 64}}), (465, {"title": "fee too low"}), None, "refused"),
    ((400, {"error": "missing inputs, already spent"}), (401, {}), None, "refused"),
    ((400, {"error": "x"}), (200, {"txid": "T", "txStatus": "REJECTED"}), b"raw", "sent"),
    ((400, {"error": "txn-already-known"}), (401, {}), None, "unsure"),
    ((400, {"error": "x"}), (503, {}), None, "unsure"),
    ((401, {}), (403, {}), None, "unsure"),
    (OSError(), OSError(), None, "unsure"),
    ((400, {"error": "x"}), (400, {}), payments.Unreachable(), "unsure"),
    ((200, {"txid": "T"}), (200, {"txid": "T", "txStatus": "RECEIVED"}), None, "sent"),
    (OSError(), (200, {"txid": "T", "txStatus": "RECEIVED"}), None, "unsure"),
])
def test_what_the_network_services_say(bitails, arc, found, result):
    asked = []

    def post(url, body):
        asked.append(url)
        answer = bitails if url == broadcast.BITAILS else arc
        if isinstance(answer, Exception):
            raise answer
        return answer

    def look_up(txid):
        if isinstance(found, Exception):
            raise found
        return found, False
    assert broadcast.pass_on(b"\1", "T", post, look_up) == result and len(asked) <= 2


def test_known_already_in_any_spelling_is_not_a_refusal():
    for text in ("257: txn-already-in-mempool", "Transaction already in the mempool", "txn-already-known"):
        assert broadcast._vote(broadcast.BITAILS, "aa", 400, {"error": text}) == broadcast.UNSURE
    assert broadcast._vote(broadcast.BITAILS, "aa", 400, {"error": "inputs already spent"}) == broadcast.REFUSED


def test_a_strange_answer_is_unsure_and_not_a_refusal():
    def post(url, body):
        raise RecursionError
    assert broadcast.pass_on(b"x", "aa", post, lambda txid: (None, False)) == broadcast.UNSURE


def test_a_turned_around_signature_is_not_a_second_one():
    from cryptography.hazmat.primitives.asymmetric import utils
    from sensora_core.keys import ORDER, Key, verify
    key, doc = Key.new(), {"a": 1}
    good = key.sign("quote", doc)
    r, s = utils.decode_dss_signature(bytes.fromhex(good))
    assert verify(key.public, "quote", doc, good)
    assert not verify(key.public, "quote", doc, utils.encode_dss_signature(r, ORDER - s).hex())


def test_every_service_gets_it_and_a_hanging_one_holds_nobody_up():
    import threading
    held, given = threading.Event(), []

    def post(url, body):
        given.append(url)
        if url == broadcast.BITAILS:
            held.wait(5)
        return 200, {"txid": "T", "txStatus": "SEEN_ON_NETWORK"}
    assert broadcast.pass_on(b"\1", "T", post, None) == broadcast.SENT and not held.is_set()
    held.set()
    assert set(given) == {broadcast.BITAILS, broadcast.ARC}
