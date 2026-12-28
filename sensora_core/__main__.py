"""python -m sensora_core <command>. See sensora_core/README.md."""
import argparse
import getpass
import json
import sqlite3
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from . import address, buyer, channel, documents, exact, proof, recorder, selling, server, sources
from .keys import Key, public_der
from .store import Store


REFUSED = {"check": "Do not buy", "quote": "Do not buy", "collect": "Not collected", "verify": "Not good"}


def _state(folder: Path) -> tuple[Key, bytes]:
    folder.mkdir(parents=True, exist_ok=True)
    key, saved = Key.load_or_create(folder / "sensor.key"), folder / "modifier.txt"
    if not saved.exists():
        saved.write_text(address.find_modifier(public_der(key.public)).hex() + "\n")
    return key, bytes.fromhex(saved.read_text().strip())


def _source(config: dict):
    if config.get("simulated"):
        return sources.Simulated()
    return sources.HttpJson(config["url"], config["kind"], config["fields"], config.get("decimals", 1))


def _owners(path: str) -> list[dict]:
    """The owner chain in a file: one statement, or a list of them."""
    found = json.loads(Path(path).read_text())
    return found if isinstance(found, list) else [found]


class Sensor:
    """One sensor: its key, its settings, its record and its own web address."""

    def __init__(self, config_file: Path, folder: Path, host: str | None = None, book: exact.Book | None = None):
        self.config = config = json.loads(config_file.read_text())
        self.key, self.modifier = _state(folder)
        self.owners = _owners(config["owner_statement"])
        self.every, self.source = config["every_seconds"], _source(config["source"])
        self.store = Store(str(folder / "sensora_v3.db"))
        self.service = {"kind": self.source.kind, "every_seconds": self.every, "simulated": self.source.simulated}
        price, seller = config.get("price_sats_per_reading"), None
        if price is not None:
            if book is None:
                book = exact.Book(str(folder / "amounts.db"))
                book.watch()
            seller = selling.Seller(self.key, self.store, documents.check_owners(self.owners)["pay_to"], price,
                                    unconfirmed_limit=config.get("wait_for_block_over_sats", selling.UNCONFIRMED_LIMIT),
                                    book=book)
            self.service["price_sats_per_reading"] = price
        now = int(time.time())
        advert = self._advert(now)
        documents.check_advert(advert, now)
        self.shop, self.indexers, self.announced = server.Shop(self.key, self.store, advert, seller, self._channels(folder, advert)), config.get("indexers", []), 0
        self.web = server.make_server(host or advert["address"], config["port"], self.shop)
        self.place = f"[{advert['address']}]:{config['port']}"

    def _channels(self, folder: Path, advert: dict) -> channel.Channels | None:
        """Payment channels are apart from selling: a sensor can have one without the other. When the settings have none any
        more, the open ones still go on to their end."""
        settings, file = self.config.get("channel"), folder / "channels.db"
        if settings is None and not file.exists():
            return None
        price = self.config.get("price_sats_per_reading")
        if settings is None:
            settings = {"price_sats_per_reading": 1, "only_buyers": []}
        elif isinstance(settings, dict) and price is not None and settings.get("price_sats_per_reading") != price:
            raise ValueError("the channel's price must be the same as price_sats_per_reading")
        return channel.Channels(self.key, Key.load_or_create(folder / "channel.key"), self.store, documents.check_owners(self.owners)["pay_to"],
                                advert["address"], settings, str(file))

    def _tend(self) -> None:
        while True:
            try:
                self.shop.channels.tend(int(time.time()))
            except Exception as error:
                print(f"{self.place}: channels: {type(error).__name__}: {error}", file=sys.stderr, flush=True)
            time.sleep(60)

    def _advert(self, now: int) -> dict:
        return documents.advert(self.key, self.owners, self.config["prefix"], self.modifier, self.config["port"], [self.service],
                                now, self.config.get("area"), bool(self.config.get("exact_area")))

    def announce(self, now: int) -> None:
        """Once an hour: signs a new advert, and sends it to the indexers in the settings so that buyers can find it."""
        if now - self.announced < 3600:
            return
        self.announced, self.shop.advert = now, self._advert(now)
        for url in self.indexers:
            try:
                buyer.post(url, "/v3/adverts", self.shop.advert)
            except (OSError, ValueError) as error:
                self.announced = now - 3300  # try again in five minutes
                print(f"{self.place}: not listed at {url}: {error}", file=sys.stderr, flush=True)

    def step(self, now: int) -> None:
        """One reading, then sign and record whatever hour has finished."""
        self.announce(now)
        try:
            self.store.add(proof.reading(now, self.source.kind, self.source.read()))
        except (OSError, ValueError) as error:
            print(f"{self.place}: no reading this time: {error}", file=sys.stderr, flush=True)
        self.store.close_hours(self.key, now)
        recorder.record_hours(self.store, self.key.public)

    def _loop(self) -> None:
        while True:
            try:
                self.step(int(time.time()))
            except Exception as error:  # one sensor's trouble must not end the loop, or stop the others
                print(f"{self.place}: {type(error).__name__}: {error}", file=sys.stderr, flush=True)
            time.sleep(self.every)

    def start(self) -> None:
        threading.Thread(target=self.web.serve_forever, daemon=True).start()
        threading.Thread(target=self._loop, daemon=True).start()
        if self.shop.channels:
            threading.Thread(target=self._tend, daemon=True).start()
        print(f"Answering at {self.place}", flush=True)


def serve(configs: Path, data: Path) -> None:
    """Every sensor NAME.json in one folder, in one process: each with its own key, address and record in data/NAME."""
    started = 0
    data.mkdir(parents=True, exist_ok=True)
    book = None
    for file in sorted(configs.glob("*.json")):
        if file.name.endswith(".owner.json"):
            continue
        try:
            if book is None and json.loads(file.read_text()).get("price_sats_per_reading") is not None:
                (data / "_payments").mkdir(exist_ok=True)  # `install` makes it on a server, where this program can't
                book = exact.Book(str(data / "_payments" / "amounts.db"))  # one for all: they may be paid at the same address
                book.watch()
            Sensor(file, data / file.stem, book=book).start()
            started += 1
        except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as error:
            print(f"{file.stem} not started: {type(error).__name__}: {error}", file=sys.stderr, flush=True)
    if not started:
        sys.exit("No sensor could start.")
    threading.Event().wait()


def _when(text: str) -> int:
    """2027-01-31 or 2027-01-31T14, in UTC."""
    return int(datetime.strptime(text, "%Y-%m-%dT%H" if "T" in text else "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp())


def ask_quote(args) -> dict:
    advert = buyer.check_advert(args.url)
    if any(service.get("simulated") for service in advert["services"]) and not args.simulated:
        raise documents.Refused("its readings are made up; add --simulated to buy them for a test")
    key = Key.load_or_create(args.buyer_key)
    wanted = selling.order(key, advert["sensor_key"], _when(args.start), _when(args.end), args.exact)
    quote = buyer.post(args.url, "/v3/quote", wanted)["quote"]
    pay = selling.check_quote(quote, advert, wanted, args.most, int(time.time()))
    Path(args.quote_file).write_text(json.dumps(quote, indent=2))
    return pay


def collect(args) -> dict:
    quote, key = json.loads(Path(args.quote_file).read_text()), Key.load_or_create(args.buyer_key)
    return selling.collect_all(lambda path, body: buyer.post(args.url, path, body), key, quote, args.txid)


def check(args) -> dict:
    """Remembers each sensor's owners, so that a thief is noticed the next time."""
    file = Path(args.known)
    known = json.loads(file.read_text()) if file.exists() else {}
    found = buyer.check_sensor(args.url)
    if found["sensor_id"] in known:
        if not documents.continues(found["owners"], known[found["sensor_id"]]):
            raise documents.Refused("the owner is not the one you knew, and that owner did not sign the change")
    elif any(doc["sensor_key"] == found["sensor_key"] for owners in known.values() for doc in owners):
        raise documents.Refused("you know this sensor under another owner; it may have been stolen")
    file.write_text(json.dumps({**known, found["sensor_id"]: found["owners"]}))
    return {name: value for name, value in found.items() if name != "owners"}


def verify(args) -> dict:
    """A delivery saved from the marketplace page or by someone else: {"quote", "hours"}."""
    saved = json.loads(Path(args.file).read_text())
    try:
        found = selling.check_delivery(saved["quote"], saved["hours"])
        return {"sensor_key": saved["quote"]["sensor_key"], "readings": len(found["readings"]), "hours": found["hours"],
                "warnings": found["warnings"]}
    except (KeyError, TypeError):
        raise documents.Refused("this is not a saved delivery") from None


def sign_ownership(args) -> list[dict] | dict:
    now = int(time.time())
    if args.owner_key:
        if args.command == "own" and not args.pay_to:
            raise documents.Refused("name the address to be paid at with --pay-to: the key in this file is not a wallet")
        if args.command in ("change", "withdraw") and not Path(args.owner_key).exists():
            raise documents.Refused(f"there is no file {args.owner_key}")
        wallet = Key.load_or_create(args.owner_key)
    else:
        wallet = Key.from_wif(getpass.getpass(f"{'New' if args.command == 'accept' else 'Present'} owner's wallet key (WIF), not shown and not saved: "))
    if args.command == "own":
        return [documents.owner_statement(wallet, args.sensor_key, now, args.pay_to)]
    if args.command == "withdraw":
        return documents.withdrawal(wallet, _owners(args.owners), now)
    if args.command == "accept":
        return documents.accept_owner(wallet, _owners(args.owners), args.sensor_key, args.pay_to)
    if not (args.new_sensor_key or args.new_wallet_key or args.pay_to):
        raise documents.Refused("name a new sensor key, a new wallet key or a new payment address")
    return documents.change_owner(wallet, _owners(args.owners), now, args.new_wallet_key, args.new_sensor_key, args.pay_to)


def main() -> None:
    parser = argparse.ArgumentParser(prog="sensora_core")
    parser.add_argument("--folder", default="sensor", help="where the sensor keeps its key and data")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("key", help="on the sensor: make its key if there is none, and show the public part")
    show = commands.add_parser("address", help="on the sensor: its address in a network")
    show.add_argument("prefix", help="the network, such as 2001:db8:1:2::/64")
    where = "on the owner's own computer, never on the sensor: "
    own = commands.add_parser("own", help=where + "sign that a new sensor is yours")
    own.add_argument("sensor_key")
    change = commands.add_parser("change", help=where + "sell a sensor, replace its lost or stolen key, or be paid at another address")
    change.add_argument("owners", help="the file that `own` or `change` made")
    change.add_argument("--new-sensor-key")
    change.add_argument("--new-wallet-key", help="the public key of the new owner's wallet; needs a new sensor key too")
    accept = commands.add_parser("accept", help="on the NEW owner's computer: take over a sensor that was sold to you")
    accept.add_argument("owners")
    accept.add_argument("sensor_key", help="the key you made on the sensor yourself, as `key` shows it")
    stop = commands.add_parser("withdraw", help=where + "sign that a sensor must not be sold")
    stop.add_argument("owners")
    for command in (own, change, accept, stop):
        command.add_argument("--owner-key", metavar="FILE", help="sign with the key in this file, which holds no money, instead of a "
                                                                 "wallet's key; `own` and `accept` make it on first use")
    for command in (own, change, accept):
        command.add_argument("--pay-to", metavar="ADDRESS", help="the BSV address to be paid at, of any wallet of the owner; use a new one, only "
                                                                       "for this, and another for each computer that runs sensors")
    start = commands.add_parser("run", help="on the sensor: read, sign, record and answer")
    start.add_argument("config")
    start.add_argument("--host", help="listen here instead of on the key-based address (for trying things out)")
    several = commands.add_parser("serve", help="on a server: run every sensor in a folder of settings, in one process")
    several.add_argument("configs")
    several.add_argument("data")
    test = commands.add_parser("check", help="as a buyer: test a sensor and its free sample")
    test.add_argument("url", help="http://[address]:port")
    test.add_argument("--known", default="known_sensors.json", help="where the owners of sensors you checked are kept")
    ask = commands.add_parser("quote", help="as a buyer: ask the price of some hours or days. Pays nothing")
    ask.add_argument("url")
    ask.add_argument("start", help="2027-01-31 or 2027-01-31T14 (UTC)")
    ask.add_argument("end")
    ask.add_argument("--most", type=int, required=True, help="the most you would pay, in satoshis")
    ask.add_argument("--simulated", action="store_true", help="accept made-up readings, for a test")
    ask.add_argument("--exact", action="store_true", help="ask for an exact sum, for a wallet that cannot add a memo")
    get = commands.add_parser("collect", help="as a buyer: get the readings after your own wallet has paid the quote")
    get.add_argument("url")
    get.add_argument("txid", nargs="?", help="leave it out when you were quoted an exact sum")
    for command in (ask, get):
        command.add_argument("--quote-file", default="quote.json")
        command.add_argument("--buyer-key", default="buyer.key", help="made on first use; it holds no money")
    commands.add_parser("verify", help="test a saved delivery, and look its receipts up on the blockchain").add_argument("file")
    args = parser.parse_args()

    if args.command == "key":
        print(_state(Path(args.folder))[0].public)
    elif args.command == "address":
        key, modifier = _state(Path(args.folder))
        print(address.make(args.prefix, modifier, public_der(key.public)))
    elif args.command in ("own", "change", "accept", "withdraw"):
        try:
            print(json.dumps(sign_ownership(args), indent=2))
        except ValueError as reason:
            sys.exit(f"Not signed: {reason}")
    elif args.command == "run":
        Sensor(Path(args.config), Path(args.folder), args.host).start()
        threading.Event().wait()
    elif args.command == "serve":
        serve(Path(args.configs), Path(args.data))
    else:
        act = {"check": lambda: check(args), "quote": lambda: ask_quote(args), "collect": lambda: collect(args),
               "verify": lambda: verify(args)}
        try:
            print(json.dumps(act[args.command](), indent=2, ensure_ascii=False))
        except documents.Refused as reason:
            sys.exit(f"{REFUSED[args.command]}: {reason}")
        except OSError as error:
            sys.exit(f"The sensor could not be reached: {error}")


if __name__ == "__main__":
    main()
