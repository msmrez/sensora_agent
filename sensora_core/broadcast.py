"""Hands a transaction that somebody signed to the BSV network. It can pass one on or not; it can't change one, and holds no key."""
import json
import queue
import re
import threading

from . import payments

BITAILS = "https://api.bitails.io/tx/broadcast"
ARC = "https://arc.gorillapool.io/v1/tx"
SEEN = ("SEEN_ON_NETWORK", "ACCEPTED_BY_NETWORK", "MINED", "SEEN_MULTIPLE_NODES")
TURNED_DOWN = ("REJECTED", "DOUBLE_SPEND_ATTEMPTED")
SENT, REFUSED, UNSURE = "sent", "refused", "unsure"


def _post(url: str, body: dict) -> tuple[int, dict]:
    status, text = payments.talk(url, body)
    try:
        return status, json.loads(text)
    except ValueError:
        return status, {}


def _vote(url: str, txid: str, status: int, answer) -> str | None:
    """What one service says about a payment. None when it won't serve us at all."""
    if status in (401, 403):
        return None
    if not isinstance(answer, dict) or status in (404, 408, 429) or status >= 500:
        return UNSURE
    state = str(answer.get("txStatus", ""))
    if answer.get("txid") == txid and status < 300 and (url == BITAILS or state in SEEN):
        return SENT
    if re.search(r"already[^a-z]{0,5}(known|in\b)", json.dumps(answer).lower()):
        return UNSURE  # it may be there; looking it up decides
    return REFUSED if status >= 400 or state in TURNED_DOWN or answer.get("error") else UNSURE


def pass_on(raw: bytes, txid: str, post=_post, look_up=payments.look_up) -> str:
    """Hands a signed transaction to the network. "sent" once a service has it, "refused" when every one that serves us turned
    it down and nobody has it, and "unsure" otherwise. Every service is given it at the same time, so one that lies or hangs
    can't keep it from the others."""
    votes, services = queue.Queue(), ((BITAILS, "raw"), (ARC, "rawTx"))

    def give(url: str, name: str) -> None:
        try:
            votes.put(_vote(url, txid, *post(url, {name: raw.hex()})))
        except Exception:  # whatever went wrong here, the payment may be on its way
            votes.put(UNSURE)
    for service in services:
        threading.Thread(target=give, args=service, daemon=True).start()
    said = []
    for _ in services:
        said.append(votes.get())
        if said[-1] == SENT:
            return SENT
    try:
        if look_up(txid)[0] is not None:
            return SENT
    except Exception:
        return UNSURE
    said = [vote for vote in said if vote]
    return REFUSED if said and all(vote == REFUSED for vote in said) else UNSURE
