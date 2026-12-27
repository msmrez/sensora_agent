"""python -m sensora_core <command>. See sensora_core/README.md."""
import argparse
import getpass
import json
import sys
import threading
import time
from pathlib import Path

from . import address, buyer, documents, proof, recorder, server, sources
from .keys import Key, public_der
from .store import Store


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


class Sensor:
    """One sensor: its key, its settings, its record and its own web address."""

    def __init__(self, config_file: Path, folder: Path, host: str | None = None):
        config = json.loads(config_file.read_text())
        self.key, modifier = _state(folder)
        owner = json.loads(Path(config["owner_statement"]).read_text())
        self.every, self.source = config["every_seconds"], _source(config["source"])
        self.store = Store(str(folder / "sensora_v3.db"))
        service = {"kind": self.source.kind, "every_seconds": self.every, "simulated": self.source.simulated}
        advert = documents.advert(self.key, owner, config["prefix"], modifier, config["port"], [service],
                                  int(time.time()), config.get("area"))
        documents.check_advert(advert, int(time.time()))
        self.web = server.make_server(host or advert["address"], config["port"], advert, self.store)
        self.place = f"[{advert['address']}]:{config['port']}"

    def step(self, now: int) -> None:
        """One reading, then sign and record whatever hour has finished."""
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
        print(f"Answering at {self.place}", flush=True)


def serve(configs: Path, data: Path) -> None:
    """Every sensor NAME.json in one folder, in one process: each with its own key, address and record in data/NAME."""
    started = 0
    for file in sorted(configs.glob("*.json")):
        if file.name.endswith(".owner.json"):
            continue
        try:
            Sensor(file, data / file.stem).start()
            started += 1
        except (OSError, ValueError, KeyError) as error:
            print(f"{file.stem} not started: {type(error).__name__}: {error}", file=sys.stderr, flush=True)
    if not started:
        sys.exit("No sensor could start.")
    threading.Event().wait()


def main() -> None:
    parser = argparse.ArgumentParser(prog="sensora_core")
    parser.add_argument("--folder", default="sensor", help="where the sensor keeps its key and data")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("key", help="on the sensor: make its key if there is none, and show the public part")
    show = commands.add_parser("address", help="on the sensor: its address in a network")
    show.add_argument("prefix", help="the network, such as 2001:db8:1:2::/64")
    for name, text in (("own", "sign that a sensor is yours"), ("withdraw", "sign that a sensor must not be sold")):
        own = commands.add_parser(name, help=f"on the seller's own computer, never on the sensor: {text}")
        own.add_argument("sensor_key")
    start = commands.add_parser("run", help="on the sensor: read, sign, record and answer")
    start.add_argument("config")
    start.add_argument("--host", help="listen here instead of on the key-based address (for trying things out)")
    several = commands.add_parser("serve", help="on a server: run every sensor in a folder of settings, in one process")
    several.add_argument("configs")
    several.add_argument("data")
    check = commands.add_parser("check", help="as a buyer: test a sensor and its free sample")
    check.add_argument("url", help="http://[address]:port")
    args = parser.parse_args()

    if args.command == "key":
        print(_state(Path(args.folder))[0].public)
    elif args.command == "address":
        key, modifier = _state(Path(args.folder))
        print(address.make(args.prefix, modifier, public_der(key.public)))
    elif args.command in ("own", "withdraw"):
        wallet = Key.from_wif(getpass.getpass("Wallet key (WIF), not shown and not saved: "))
        sign = documents.owner_statement if args.command == "own" else documents.withdrawal
        print(json.dumps(sign(wallet, args.sensor_key, int(time.time())), indent=2))
    elif args.command == "run":
        Sensor(Path(args.config), Path(args.folder), args.host).start()
        threading.Event().wait()
    elif args.command == "serve":
        serve(Path(args.configs), Path(args.data))
    elif args.command == "check":
        try:
            print(json.dumps(buyer.check_sensor(args.url), indent=2, ensure_ascii=False))
        except documents.Refused as reason:
            sys.exit(f"Do not buy: {reason}")
        except OSError as error:
            sys.exit(f"The sensor could not be reached: {error}")


if __name__ == "__main__":
    main()
