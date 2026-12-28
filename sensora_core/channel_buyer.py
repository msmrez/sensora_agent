"""The buyer's side of a payment channel (see channel.py): a small program that its owner runs on their own computer.

    python -m sensora_core.channel_buyer key                      its public key, for the sensor's owner to invite
    python -m sensora_core.channel_buyer address                  where to send the money for a channel, from any wallet
    python -m sensora_core.channel_buyer open URL ...             puts all of it in a channel with the sensor at URL
    python -m sensora_core.channel_buyer buy --count 12           buys readings, oldest first; --follow waits for new ones
    python -m sensora_core.channel_buyer close                    ends the channel; what is left goes back to your wallet
    python -m sensora_core.channel_buyer refund                   if the sensor is gone: all of it back, after the channel's end
    python -m sensora_core.channel_buyer take-out                 sends money that is in no channel back to your wallet
    python -m sensora_core.channel_buyer status

What is sent to its address is the most it can ever spend. It connects to the sensor's own IPv6 address, which was made from
the sensor's key, and to nothing in between. The key is in `money.key` in its folder: without that file and `channel.json`,
the money of an open channel is gone.
"""
import argparse
import json
import os
import sys
import time
import urllib.parse
import ipaddress
from pathlib import Path

from . import broadcast, buyer, channel, documents, payments, proof, transactions
from .documents import Refused
from .keys import Key, bsv_address

UNSPENT = "https://api.bitails.io/address/{}/unspent?from=0&limit=100"
FEE_PER_KB = 100   # satoshis
COIN, OUTPUT = 149, 80  # bytes of a signed input, and of the deposit's output
REFUND_WAIT = 2 * 3600  # seconds; the network's clock runs behind, so a refund counts about an hour after the channel's end
PREPARED, OPEN, ENDED = "prepared", "open", "ended"


def coins_at(address: str, ask=payments._ask) -> list[tuple[str, int]]:
    """[(transaction id, output number)] that a service lists for an address. What each holds is read from the transaction."""
    try:
        found = ask(UNSPENT.format(address))
        return [(str(item["txid"]), int(item["vout"])) for item in json.loads(found)["unspent"]] if found else []
    except payments.BROKEN:
        raise OSError("the money at this address could not be looked up; try again soon") from None


class ChannelBuyer:
    def __init__(self, folder: str | Path, post=buyer.post, check=buyer.check_advert, look_up=payments.look_up,
                 pass_on=broadcast.pass_on, coins=coins_at, clock=time.time):
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.key = Key.load_or_create(self.folder / "money.key")
        self.address = bsv_address(self.key.public)
        self.post, self.check, self.look_up, self.pass_on, self.coins, self.clock = post, check, look_up, pass_on, coins, clock
        self.file = self.folder / "channel.json"
        self.now = json.loads(self.file.read_text()) if self.file.exists() else None

    def _save(self, **changes) -> None:
        """On disk before anything is sent, so a crash never forgets a signature or a refund."""
        self.now = {**(self.now or {}), **changes}
        fresh = self.file.with_suffix(".new")
        _write(fresh, json.dumps(self.now, indent=1))
        os.replace(fresh, self.file)
        if os.name != "nt":  # Windows has no such step for folders
            folder = os.open(self.folder, os.O_RDONLY)
            os.fsync(folder)
            os.close(folder)

    def _time(self) -> int:
        return int(self.clock())

    def _money(self) -> list[tuple[str, int, int]]:
        """This program's own coins, each read from its transaction, so a service can't misstate one. A coin that costs more to
        spend than it is worth is left alone."""
        mine, script, worth = [], payments.pay_script(self.address), transactions.fee(COIN, FEE_PER_KB)
        for txid, place in self.coins(self.address):
            try:
                raw = self.look_up(txid)[0]
                if raw is None:
                    raise OSError("money has arrived here, but it can't be read yet. Don't send more; try again in a minute")
                outs = payments.outputs(raw)
            except payments.Unreachable:
                raise OSError("a payment to this address could not be looked up; try again soon") from None
            except IndexError:
                continue
            if place < len(outs) and outs[place][1] == script and outs[place][0] > worth:
                mine.append((txid, place, outs[place][0]))
        return mine

    # --- opening

    def open(self, url: str, back_to: str, most_per_reading: int, most_deposit: int, simulated: bool = False, here: bool = False) -> dict:
        """`here` lets a test reach a sensor at another address than its own."""
        if self.now and self.now["state"] == PREPARED:
            return self._start()  # it stopped halfway: the same deposit once more, never a second one
        if self.now and self.now["state"] == OPEN:
            raise Refused("there is an open channel; close it first")
        _address(back_to)
        if back_to == self.address:
            raise Refused("name an address of your own wallet, not this program's")
        advert = self.check(url)
        if not here and not _is(urllib.parse.urlsplit(url).hostname, advert["address"]):
            raise Refused("connect to the sensor's own IPv6 address; a channel is never opened through anything in between")
        if any(service.get("simulated") for service in advert["services"]) and not simulated:
            raise Refused("its readings are made up; add --simulated to buy them for a test")
        coins, now = self._money(), self._time()
        total = sum(sats for *_, sats in coins)
        sats = total - transactions.fee(10 + len(coins) * COIN + OUTPUT, FEE_PER_KB)
        if not coins or sats < 1:
            raise Refused(f"there is no money yet; send some to {self.address}")
        if sats > most_deposit:
            raise Refused(f"there are {total} satoshis here, over your limit of {most_deposit} for one deposit")
        signed = self.post(url, "/v3/channel/terms", channel.ask(self.key, advert["sensor_key"], now))["terms"]
        terms = channel.check_terms(signed, advert, self.key.public, most_per_reading, now)
        if not terms["least_sats"] <= sats <= terms["most_sats"]:
            raise Refused(f"this sensor takes deposits of {terms['least_sats']} to {terms['most_sats']} satoshis, and {sats} would be left for one")
        raw = transactions.spend_all(self.key, coins, [(sats, transactions.both_script(self.key.public, terms["channel_key"]))])
        deposit = channel.deposit_document(self.key, terms, transactions.txid(raw), 0, sats, back_to)
        back, theirs = channel.refund(terms, deposit), self.post(url, "/v3/channel/refund", {"terms": signed, "deposit": deposit}).get("signature")
        if not back.signed_by(terms["channel_key"], theirs):
            raise Refused("the sensor did not sign the refund, so no money was sent")
        self._save(state=PREPARED, url=url, terms=signed, deposit=deposit, raw=raw.hex(), first=channel.closing(terms, deposit, 0).sign(self.key),
                   refund=back.raw([transactions.unlock_both(back.sign(self.key), theirs)]).hex(), paid=0, after=-1, got=0, pending=None, closing=None)
        return self._start()

    def _start(self) -> dict:
        raw = bytes.fromhex(self.now["raw"])
        if self._time() >= self.now["terms"]["close_before"] and transactions.spent(raw) <= set(self.coins(self.address)):
            self._put_away()
            raise Refused("the sensor's terms ran out before the deposit went out. The money is still here; run `open` again")
        if self.pass_on(raw, transactions.txid(raw)) == broadcast.REFUSED:
            # Services also turn down one that they took before, so what counts is whether the money is still here.
            if transactions.spent(raw) <= set(self.coins(self.address)):
                self._put_away()
                raise Refused("the network turned the deposit down, so no channel was opened. The money is still at this program's address. "
                              "If a later look shows that it went out after all, `refund` brings it back")
            raise Refused("the network doesn't show the deposit yet. Run the same command again in a minute")
        self.post(self.now["url"], "/v3/channel/start", {"terms": self.now["terms"], "deposit": self.now["deposit"], "raw": self.now["raw"],
                                                         "payment": self.now["first"]})
        self._save(state=OPEN)
        return self.status()

    def _put_away(self) -> None:
        os.replace(self.file, self.folder / f"channel-{self.now['terms']['id']}.json")
        self.now = None

    # --- using it

    def _open(self) -> dict:
        if self.now is None:
            raise Refused("there is no channel")
        if self.now["state"] == PREPARED:
            self._start()
        return self.now

    def _ask(self, what: str, **more) -> dict:
        return self.post(self.now["url"], f"/v3/channel/{what}", channel.request(self.key, self.now["terms"]["id"], what, self._time(), **more))

    def buy(self, count: int, since: int = 0) -> list[dict]:
        """Up to `count` readings from `since` on, after the ones it already has. Fewer when there are fewer, or the deposit is used up."""
        now = self._open()
        if now["pending"]:  # paid, but the answer never came
            return self._collect()
        if now["closing"]:
            raise Refused("this channel is closing")
        terms, deposit, after = now["terms"], now["deposit"], max(now["after"], since - 1)
        price = terms["price_sats_per_reading"]
        left = (deposit["sats"] - terms["close_fee"] - now["paid"]) // price
        if left < 1:
            raise Refused("the deposit is used up; close the channel")
        if count < 1:
            raise Refused("ask for 1 reading or more")
        answer = self._ask("look", after=after)
        if answer.get("state") != OPEN:
            raise Refused("the sensor has closed this channel. Run `close` to finish it here too")
        there = answer.get("readings")
        count = min(count, left, channel.MOST_READINGS, there if type(there) is int else 0)
        if count < 1:
            return []
        paid = now["paid"] + count * price
        self._save(pending={"paid": paid, "after": after, "count": count,
                            "payment": channel.closing(terms, deposit, paid).sign(self.key)})
        return self._collect()

    def _collect(self) -> list[dict]:
        """One batch at most is ever paid and not there yet, so that is the most a bad sensor can take."""
        now, wanted = self.now, self.now["pending"]
        found = channel.open_batch(self.key, self._ask("buy", **wanted), now["terms"], wanted["after"], wanted["count"], wanted["paid"])
        folder = self.folder / f"readings-{now['terms']['id']}"
        folder.mkdir(exist_ok=True)
        _write(folder / f"{wanted['paid']:012}.json", json.dumps(found, ensure_ascii=False))
        self._save(paid=wanted["paid"], after=found[-1]["reading"]["time"], got=now["got"] + len(found), pending=None)
        return [entry["reading"] for entry in found]

    def close(self) -> dict:
        now = self._open()
        terms, deposit = now["terms"], now["deposit"]
        if now["pending"] and not now["closing"]:  # paid already, so get those readings first
            try:
                self._collect()
            except (OSError, Refused) as reason:
                print(f"The last batch could not be collected: {reason}", file=sys.stderr)
            now = self.now
        if not now["closing"]:
            answer = self._ask("close")
            self._save(closing=self._closing(answer).hex(), final=answer["paid"])
        raw = bytes.fromhex(self.now["closing"])
        if self.pass_on(raw, transactions.txid(raw)) != broadcast.SENT:  # the sensor sends it too
            raise Refused("the closing payment is signed, but not seen on the network yet; run close again in a minute")
        done = {"transaction": transactions.txid(raw), "paid": self.now["final"], "fee": terms["close_fee"], "readings": now["got"],
                "back_to_you": deposit["sats"] - terms["close_fee"] - self.now["final"], "at": deposit["back_to"]}
        self._save(state=ENDED)
        self._put_away()
        return done

    @documents.reads_strangers
    def _closing(self, answer: dict) -> bytes:
        """The closing payment, put together here from both signatures. So nothing but what this buyer signed can come out."""
        terms, deposit, paid, (mine, theirs) = self.now["terms"], self.now["deposit"], answer["paid"], answer["signatures"]
        final = channel.closing(terms, deposit, paid)
        if paid > max(self.now["paid"], (self.now["pending"] or {"paid": 0})["paid"]) or not final.signed_by(self.key.public, mine) \
                or not final.signed_by(terms["channel_key"], theirs):
            raise Refused("the sensor closed with something else than what you signed")
        return final.raw([transactions.unlock_both(mine, theirs)])

    def refund(self) -> dict:
        """For when the sensor is gone. It needs nobody else. It also tries deposits that were put away without an end."""
        kept = [json.loads(file.read_text()) for file in sorted(self.folder.glob("channel-*.json"))]
        found = ([self.now] if self.now else []) + [one for one in kept if one["state"] != ENDED]
        if not found:
            raise Refused("there is no channel")
        late = [one for one in found if self._time() >= one["terms"]["until"] + REFUND_WAIT]
        if not late:
            first = min(one["terms"]["until"] for one in found) + REFUND_WAIT
            raise Refused(f"the refund counts from {time.strftime('%Y-%m-%d %H:%M', time.gmtime(first))} UTC on. Until then, `close` is the way")
        unsure = False
        for one in late:
            raw = bytes.fromhex(one["refund"])
            said = self.pass_on(raw, transactions.txid(raw))
            if said == broadcast.UNSURE:
                unsure = True  # the others may still go through
                continue
            if self.now and one["terms"]["id"] == self.now["terms"]["id"]:  # either way this folder is free for a new channel
                self._save(state=ENDED if said == broadcast.SENT else self.now["state"])
                self._put_away()
            elif said == broadcast.SENT:
                _write(self.folder / f"channel-{one['terms']['id']}.json", json.dumps({**one, "state": ENDED}, indent=1))
            if said == broadcast.SENT:
                return {"transaction": transactions.txid(raw), "back_to_you": payments.outputs(raw)[0][0], "at": one["deposit"]["back_to"]}
        if unsure:
            raise OSError("the network did not say whether it took the refund")
        raise Refused("the network did not take the refund. Most likely the sensor closed the channel already: look for a payment to "
                      f"{late[0]['deposit']['back_to']}. If there is none, run `refund` again later")

    def take_out(self, address: str) -> dict:
        if self.now and self.now["state"] == PREPARED:
            raise Refused("this money is on its way into a channel; run `open` again to go on")
        script, coins = _address(address), self._money()
        sats = sum(coin[2] for coin in coins) - transactions.fee(10 + len(coins) * COIN + 34, FEE_PER_KB)
        if not coins or sats < 1:
            raise Refused("there is no money here")
        raw = transactions.spend_all(self.key, coins, [(sats, script)])
        if self.pass_on(raw, transactions.txid(raw)) != broadcast.SENT:
            raise Refused("the network did not take it yet; try again in a minute")
        return {"transaction": transactions.txid(raw), "satoshis": sats, "at": address}

    def status(self) -> dict:
        if self.now is None:
            return {"channel": None, "address": self.address}
        terms, deposit = self.now["terms"], self.now["deposit"]
        return {"channel": terms["id"], "state": self.now["state"], "deposit": deposit["sats"], "paid": self.now["paid"],
                "left": deposit["sats"] - terms["close_fee"] - self.now["paid"], "readings": self.now["got"],
                "price_sats_per_reading": terms["price_sats_per_reading"], "deposit_transaction": deposit["txid"],
                "close_before": terms["close_before"], "refund_from": terms["until"] + REFUND_WAIT}


def _is(host: str | None, address: str) -> bool:
    try:
        return ipaddress.ip_address(host or "") == ipaddress.ip_address(address)
    except ValueError:
        return False


def _address(text: str) -> bytes:
    try:
        return payments.pay_script(text)
    except ValueError:
        raise Refused(f"{text} is not a BSV address") from None


def _write(path: Path, text: str) -> None:
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as file:
        file.write(text)
        file.flush()
        os.fsync(file.fileno())


def _alone(folder: Path):
    """Two of these at once could sign two different payments."""
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    handle = open(folder / "in-use", "w")
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit("This program is already running with that folder.")
    return handle


def _buy(mine: ChannelBuyer, count: int, since: int, follow: bool) -> None:
    had = mine.now["got"] if mine.now else 0
    try:
        while (left := count - (mine.now["got"] if mine.now else 0) + had) > 0:
            try:
                found = mine.buy(left, since)
            except OSError as error:
                if not follow:
                    raise
                print(f"{error}; trying again", file=sys.stderr, flush=True)
                found = []
            for item in found:
                print(json.dumps(item, ensure_ascii=False), flush=True)
            if not found and not follow:
                break
            if not found:
                time.sleep(20)
    finally:
        got = (mine.now["got"] if mine.now else 0) - had
        print(f"{got} of {count} readings bought.", file=sys.stderr)
    print(json.dumps(mine.status(), indent=2), file=sys.stderr)


def _run(args) -> None:
    held = _alone(Path(args.folder))  # noqa: F841  kept open until the end
    mine = ChannelBuyer(args.folder)
    if args.command == "key":
        return print(mine.key.public)
    if args.command == "address":
        return print(mine.address)
    if args.command == "buy":
        from .__main__ import _when
        return _buy(mine, args.count, _when(args.since) if args.since else 0, args.follow)
    acts = {"open": lambda: mine.open(args.url, args.back_to, args.most_per_reading, args.most_deposit, args.simulated),
            "close": mine.close, "refund": mine.refund, "status": mine.status, "take-out": lambda: mine.take_out(args.address)}
    print(json.dumps(acts[args.command](), indent=2))


def main() -> None:
    parser = argparse.ArgumentParser(prog="sensora_core.channel_buyer")
    parser.add_argument("--folder", default="channel-buyer", help="where the key, the channel and the readings are kept")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("key", "address", "close", "refund", "status"):
        commands.add_parser(name)
    start = commands.add_parser("open")
    start.add_argument("url", help="http://[the sensor's IPv6 address]:port")
    start.add_argument("--back-to", required=True, metavar="ADDRESS", help="an address of your own wallet, for what is left at the end")
    start.add_argument("--most-per-reading", type=int, required=True, metavar="SATOSHIS")
    start.add_argument("--most-deposit", type=int, required=True, metavar="SATOSHIS")
    start.add_argument("--simulated", action="store_true", help="accept made-up readings, for a test")
    get = commands.add_parser("buy")
    get.add_argument("--count", type=int, required=True)
    get.add_argument("--since", help="2027-01-31 or 2027-01-31T14 (UTC)")
    get.add_argument("--follow", action="store_true", help="wait for new readings until there are enough")
    commands.add_parser("take-out").add_argument("address")
    args = parser.parse_args()
    try:
        _run(args)
    except KeyboardInterrupt:
        sys.exit("Stopped. Nothing is lost; go on whenever you like.")
    except ValueError as reason:
        sys.exit(f"Stopped: {reason}")
    except OSError as error:
        sys.exit(f"It did not work this time: {error}. Nothing is lost; run `status`, then go on.")


if __name__ == "__main__":
    main()
