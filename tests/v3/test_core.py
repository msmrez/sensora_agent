"""Tests of the v3 core. Needs only `cryptography` and `pytest`:  python -m pytest -q tests/v3"""
import copy
import ipaddress
import json
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from sensora_core import address, buyer, documents, encoding, proof, recorder, server, sources  # noqa: E402
from sensora_core.documents import Refused  # noqa: E402
from sensora_core.keys import Key, bsv_address, public_der, verify  # noqa: E402
from sensora_core.store import Store  # noqa: E402

NOW = 1_798_400_000
START = NOW - NOW % 3600 - 3600  # the last finished hour
PREFIX = "2001:db8:1:2::/64"
ONE = "0" * 63 + "1"


@pytest.fixture(scope="module")
def sensor():
    key = Key.new()
    return key, address.find_modifier(public_der(key.public))


@pytest.fixture(scope="module")
def wallet():
    return Key.new()


def make_advert(sensor, wallet, prefix=PREFIX, now=NOW, **changes):
    key, modifier = sensor
    owner = changes.pop("owner", None) or documents.owner_statement(wallet, key.public, NOW - 100)
    return documents.advert(key, owner, prefix, modifier, 8090, [{"kind": "pm2_5", "simulated": False}], now, **changes)


def resign(key, kind, doc, **changes):
    body = {k: v for k, v in {**doc, **changes}.items() if k != "signature"}
    return {**body, "signature": key.sign(kind, body)}


# --- the address ------------------------------------------------------------

def test_rfc3972_worked_example():
    """RFC 3972, appendix A: the standard's own numbers."""
    key_der = bytes.fromhex("305c300d06092a864886f70d0101010500034b003048024100c2c2f13730 5454f10bd9cea36844b530e9211a"
                            "4b262b16467cb7dfba1f595c0194f275be5a4d386f2c3c23825087 73c7867f9b3b9e63a09c7bc48f7a54ebef"
                            "af0203010001".replace(" ", ""))
    modifier = address.find_modifier(key_der, start=bytes.fromhex("89a8a8b2e858d8b8f2633f44d2d4ce9a"))
    assert modifier.hex() == "89a8a8b2e858d8b8f2633f44d2d4ce9b"
    assert address.make("fe80::/64", modifier, key_der) == "fe80::3c4a:5bf6:ffb4:ca6c"
    assert address.check("fe80::3c4a:5bf6:ffb4:ca6c", modifier, key_der)


def test_address_belongs_to_its_key_only(sensor):
    key, modifier = sensor
    mine = address.make(PREFIX, modifier, public_der(key.public))
    assert ipaddress.ip_address(mine) in ipaddress.ip_network(PREFIX)
    assert address.check(mine, modifier, public_der(key.public))
    assert not address.check(mine, modifier, public_der(Key.new().public))
    neighbour = str(ipaddress.ip_address(int(ipaddress.ip_address(mine)) ^ 1))
    assert not address.check(neighbour, modifier, public_der(key.public))


def test_new_network_new_address_same_key(sensor):
    key, modifier = sensor
    first, second = (address.make(p, modifier, public_der(key.public)) for p in (PREFIX, "2001:db8:9:9::/64"))
    assert first.split(":")[-4:] != second.split(":")[-4:]
    assert address.check(second, modifier, public_der(key.public))


def test_low_security_level_is_refused(sensor):
    der = public_der(sensor[0].public)
    weak = address.make(PREFIX, bytes(16), der, sec=0)
    assert address.check(weak, bytes(16), der, min_sec=0) and not address.check(weak, bytes(16), der)


def test_only_a_64_network():
    with pytest.raises(ValueError):
        address.make("2001:db8::/56", bytes(16), b"")


# --- keys and documents -----------------------------------------------------

def test_bsv_key_and_address_forms():
    key = Key.from_wif("KwDiBf89QgGbjEhKnhXJuH7LrciVrZi3qYjgd9M7rFU73sVHnoWn")  # the well-known private key 1
    assert key.public == Key.from_hex(ONE).public
    assert bsv_address(key.public) == "1BgGZ9tcN4rm9KBzDn7KprQz87SZ26SAMH"
    with pytest.raises(ValueError):
        Key.from_wif("KwDiBf89QgGbjEhKnhXJuH7LrciVrZi3qYjgd9M7rFU73sVHnoWm")


def test_key_file_is_private_and_kept(tmp_path):
    first = Key.load_or_create(tmp_path / "k")
    assert (tmp_path / "k").stat().st_mode & 0o777 == 0o600
    assert Key.load_or_create(tmp_path / "k").public == first.public


def test_a_signature_counts_for_one_kind_only():
    key = Key.new()
    signature = key.sign("advert", {"a": 1})
    assert verify(key.public, "advert", {"a": 1}, signature)
    assert not verify(key.public, "owner", {"a": 1}, signature)
    assert not verify(key.public, "advert", {"a": 2}, signature)
    assert not verify(key.public, "advert", {"a": 1}, "zz")


def test_floats_are_refused():
    with pytest.raises(ValueError):
        encoding.canonical({"value": 21.3})


def test_good_advert_passes_and_survives_json(sensor, wallet):
    advert = json.loads(json.dumps(make_advert(sensor, wallet, area="tnke7ytp")))
    body = documents.check_advert(advert, NOW)
    assert body["owner"]["pay_to"] == bsv_address(wallet.public)
    assert body["area"] == "tnke"


def test_any_change_to_an_advert_is_refused(sensor, wallet):
    advert = make_advert(sensor, wallet)
    for field, value in (("port", 1), ("address", "2001:db8:1:2::1"), ("time", NOW + 1), ("services", [])):
        with pytest.raises(Refused, match="signature"):
            documents.check_advert({**advert, field: value}, NOW)


def test_sensor_cannot_claim_an_address_not_from_its_key(sensor, wallet):
    advert = make_advert(sensor, wallet)
    for wrong in ("2001:db8:1:2::1", "not an address", None):
        with pytest.raises(Refused, match="not made from"):
            documents.check_advert(resign(sensor[0], "advert", advert, address=wrong), NOW)


def test_thief_with_the_sensor_cannot_redirect_payments(sensor, wallet):
    advert, thief = make_advert(sensor, wallet), Key.new()
    changed = {**advert["owner"], "pay_to": bsv_address(thief.public)}
    with pytest.raises(Refused, match="signature"):
        documents.check_advert(resign(sensor[0], "advert", advert, owner=changed), NOW)
    resigned = resign(wallet, "owner", advert["owner"], pay_to=bsv_address(thief.public))
    with pytest.raises(Refused, match="payment address"):
        documents.check_owner(resigned)


def test_statement_about_another_sensor_is_refused(sensor, wallet):
    other = documents.owner_statement(wallet, Key.new().public, NOW)
    with pytest.raises(Refused, match="another sensor"):
        documents.check_advert(make_advert(sensor, wallet, owner=other), NOW)


def test_only_the_owner_can_withdraw(sensor, wallet):
    advert, key = make_advert(sensor, wallet), sensor[0].public
    documents.check_advert(advert, NOW, [documents.withdrawal(Key.new(), key, NOW)])
    documents.check_advert(advert, NOW, [documents.withdrawal(wallet, Key.new().public, NOW)])
    with pytest.raises(Refused, match="withdrawn"):
        documents.check_advert(advert, NOW, [documents.withdrawal(wallet, key, NOW)])
    again = documents.owner_statement(wallet, key, NOW + 1)
    documents.check_advert(make_advert(sensor, wallet, owner=again), NOW, [documents.withdrawal(wallet, key, NOW)])


def test_identity_survives_a_new_address(sensor, wallet):
    old, new = make_advert(sensor, wallet), make_advert(sensor, wallet, prefix="2001:db8:9:9::/64", now=NOW + 5)
    current = documents.newest([new, old])
    assert list(current) == [sensor[0].public] and current[sensor[0].public]["address"] == new["address"]


def test_advert_from_the_future_is_refused(sensor, wallet):
    with pytest.raises(Refused, match="future"):
        documents.check_advert(make_advert(sensor, wallet, now=NOW + 86400), NOW)


# --- readings and proofs ----------------------------------------------------

def hour_of(sensor, count):
    rows = [(proof.reading(START + i, "pm2_5", {"pm2_5": f"{i}.0"}), proof.new_salt()) for i in range(count)]
    return proof.hour_document(sensor[0], START, [proof.leaf(*row) for row in rows], None), rows


@pytest.mark.parametrize("count", [1, 2, 3, 5, 8, 12, 13])
def test_every_reading_of_an_hour_proves(sensor, count):
    hour, rows = hour_of(sensor, count)
    items, print_ = proof.check_bundle(json.loads(json.dumps(proof.bundle(hour, rows, list(range(count))))), sensor[0].public)
    assert items == [row[0] for row in rows] and print_ == proof.fingerprint(hour)


def test_changed_reading_salt_place_or_signer_is_refused(sensor):
    good = proof.bundle(*hour_of(sensor, 12), [4])

    def broken(change):
        data = copy.deepcopy(good)
        change(data)
        with pytest.raises(Refused):
            proof.check_bundle(data, sensor[0].public)

    broken(lambda d: d["readings"][0]["reading"]["values"].update(pm2_5="4.1"))
    broken(lambda d: d["readings"][0].update(salt=proof.new_salt()))
    broken(lambda d: d["readings"][0].update(index=5))
    broken(lambda d: d["readings"][0].update(index=99))
    broken(lambda d: d["readings"][0]["path"].pop())
    broken(lambda d: d["hour"].update(count=13))
    with pytest.raises(Refused, match="another sensor"):
        proof.check_bundle(good, Key.new().public)


def test_public_fingerprint_does_not_give_the_reading_away(sensor):
    """Knowing the time and trying every possible value finds nothing, because of the salt."""
    item = proof.reading(START, "temperature_humidity", {"temperature_c": "21.3", "humidity_pct": "55.0"})
    public = proof.leaf(item, proof.new_salt())
    guesses = (proof.leaf(proof.reading(START, item["kind"], {"temperature_c": f"{t / 10:.1f}", "humidity_pct": "55.0"}),
                          "00" * 32) for t in range(150, 301))
    assert public not in guesses


def test_store_closes_finished_hours_in_a_chain(sensor):
    store = Store(":memory:")
    for offset in (0, 300, 3600, 7200):
        store.add(proof.reading(START - 3600 + offset, "pm2_5", {"pm2_5": "7.0"}))
    closed = store.close_hours(sensor[0], NOW)
    assert [(h["start"], h["count"]) for h in closed] == [(START - 3600, 2), (START, 1)]
    assert closed[0]["previous"] is None and closed[1]["previous"] == proof.fingerprint(closed[0])
    assert store.close_hours(sensor[0], NOW) == []
    assert [h["start"] for h in store.close_hours(sensor[0], NOW + 3600)] == [START + 3600]
    with pytest.raises(ValueError, match="already signed"):
        store.add(proof.reading(START + 5, "pm2_5", {"pm2_5": "7.0"}))


# --- recording at Timestamped (never contacted here) -------------------------

@pytest.fixture()
def full_store(sensor):
    store = Store(":memory:")
    for offset in (0, 3600):
        store.add(proof.reading(START - 3600 + offset, "pm2_5", {"pm2_5": "7.0"}))
    store.close_hours(sensor[0], NOW)
    return store


def test_nothing_is_sent_without_a_key(full_store, sensor, monkeypatch):
    monkeypatch.delenv("TIMESTAMPED_API_KEY", raising=False)
    assert recorder.record_hours(full_store, sensor[0].public, post=lambda *a: pytest.fail("sent")) == 0


def test_recording_sends_only_the_fingerprint_and_resumes(full_store, sensor, monkeypatch):
    monkeypatch.setenv("TIMESTAMPED_API_KEY", "ts_test")
    calls = []

    def post(body, headers, key):
        calls.append((body, headers))
        if len(calls) == 2:
            raise TimeoutError
        return {"batch_id": f"b{len(calls)}"}

    assert recorder.record_hours(full_store, sensor[0].public, post) == 1
    assert recorder.record_hours(full_store, sensor[0].public, post) == 1
    assert recorder.record_hours(full_store, sensor[0].public, post) == 0
    assert calls[1] == calls[2]  # the retry is the same request with the same Idempotency-Key
    assert set(calls[0][0]["items"][0]) == {"file_hash", "stream_id"} and calls[0][0]["method"] == "merkle"
    assert len(calls[0][0]["items"][0]["stream_id"]) <= 64


# --- a real sensor, the web side and the buyer --------------------------------

def serve(server_):
    threading.Thread(target=server_.serve_forever, daemon=True).start()
    return server_


def test_reads_a_sensor_that_answers_with_json():
    class Device(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"data": {"pm25": 12.345, "bad": "n/a"}}')

        def log_message(self, *args):
            pass

    device = serve(HTTPServer(("127.0.0.1", 0), Device))
    url = f"http://127.0.0.1:{device.server_port}/"
    assert sources.HttpJson(url, "pm2_5", {"pm2_5": "data.pm25"}).read() == {"pm2_5": "12.3"}
    for where in ("data.bad", "data.none"):
        with pytest.raises(ValueError):
            sources.HttpJson(url, "pm2_5", {"pm2_5": where}).read()
    device.shutdown()


def test_buyer_checks_a_running_sensor(full_store, sensor, wallet):
    web = serve(server.make_server("127.0.0.1", 0, make_advert(sensor, wallet, now=int(time.time())), full_store))
    base = f"http://127.0.0.1:{web.server_port}"
    found = buyer.check_sensor(base)
    assert found["sensor_key"] == sensor[0].public and len(found["sample"]) == 1
    assert found["direct"] is False  # reached at another address than its own, as through a gateway
    hours = buyer._get(f"{base}/v3/hours")["hours"]
    assert len(hours) == 2 and "readings" not in json.dumps(hours)
    web.shutdown()


def test_direct_means_the_address_in_the_advert(full_store, sensor, wallet):
    advert = make_advert(sensor, wallet)
    get = lambda url: server.answer("/v3/" + url.rsplit("/", 1)[1], advert, full_store)[1]  # noqa: E731
    assert buyer.check_sensor(f"http://[{advert['address']}]:8090", get, NOW)["direct"] is True


def test_gateway_cannot_change_a_sample(full_store, sensor, wallet):
    advert = make_advert(sensor, wallet)

    def gateway(url):
        body = copy.deepcopy(server.answer("/v3/" + url.rsplit("/", 1)[1], advert, full_store)[1])
        if url.endswith("sample"):
            body["readings"][0]["reading"]["values"]["pm2_5"] = "99.0"
        return body

    with pytest.raises(Refused):
        buyer.check_sensor("http://gateway:80", gateway, NOW)


def _has_ipv6():
    try:
        with socket.socket(socket.AF_INET6) as s:
            s.bind(("::1", 0))
        return True
    except OSError:
        return False


@pytest.mark.skipif(not _has_ipv6(), reason="this machine has no IPv6")
def test_answers_over_ipv6(full_store, sensor, wallet):
    web = serve(server.make_server("::1", 0, make_advert(sensor, wallet, now=int(time.time())), full_store))
    assert buyer.check_sensor(f"http://[::1]:{web.server_port}")["sample"]
    web.shutdown()


def test_command_line_makes_a_key_and_an_address(tmp_path):
    def command(*args):
        return subprocess.run([sys.executable, "-m", "sensora_core", "--folder", str(tmp_path / "s"), *args], cwd=ROOT,
                              capture_output=True, text=True, check=True).stdout.strip()

    public, mine = command("key"), command("address", PREFIX)
    modifier = bytes.fromhex((tmp_path / "s" / "modifier.txt").read_text().strip())
    assert address.check(mine, modifier, public_der(public)) and command("address", PREFIX) == mine


# --- several sensors on one server ---------------------------------------------

def test_one_process_runs_several_sensors_each_with_its_own_key(tmp_path, wallet, monkeypatch):
    """Without IPv6 on the test machine, the sensors listen on 127.0.0.1 at two ports; their adverts still say IPv6."""
    from sensora_core import __main__ as program
    configs, data, ports = tmp_path / "etc", tmp_path / "data", []
    configs.mkdir()
    for name in ("garden", "roof"):
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            ports.append(free.getsockname()[1])
        key = Key.load_or_create(_folder(data / name) / "sensor.key")
        owner = configs / f"{name}.owner.json"
        owner.write_text(json.dumps(documents.owner_statement(wallet, key.public, int(time.time()))))
        (configs / f"{name}.json").write_text(json.dumps({"owner_statement": str(owner), "prefix": PREFIX, "port": ports[-1],
                                                          "every_seconds": 60, "source": {"simulated": True}}))
    (configs / "broken.json").write_text("{}")  # must not stop the other two
    real = server.make_server
    monkeypatch.setattr(server, "make_server", lambda host, *rest: real("127.0.0.1", *rest))
    threading.Thread(target=program.serve, args=(configs, data), daemon=True).start()
    adverts = []
    for port in ports:
        for _ in range(50):
            try:
                adverts.append(documents.check_advert(buyer._get(f"http://127.0.0.1:{port}/v3/advert"), int(time.time())))
                break
            except OSError:
                time.sleep(0.1)
    assert len({a["sensor_key"] for a in adverts}) == 2 and len({a["address"] for a in adverts}) == 2
    assert all(a["services"][0]["simulated"] for a in adverts)


def _folder(path):
    path.mkdir(parents=True)
    return path


def test_two_readings_in_one_second_do_not_stop_a_sensor():
    store = Store(":memory:")
    store.add(proof.reading(NOW, "pm2_5", {"pm2_5": "7.0"}))
    with pytest.raises(ValueError, match="already a reading"):
        store.add(proof.reading(NOW, "pm2_5", {"pm2_5": "8.0"}))


def test_redirects_and_junk_are_refused():
    import urllib.error

    class Bad(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(302 if self.path == "/r" else 200)
            self.send_header("Location", "/ok")
            self.end_headers()
            self.wfile.write(b"[1]")

        def log_message(self, *args):
            pass

    web = serve(HTTPServer(("127.0.0.1", 0), Bad))
    with pytest.raises(urllib.error.HTTPError):
        buyer._get(f"http://127.0.0.1:{web.server_port}/r")
    with pytest.raises(Refused, match="right form"):
        buyer._get(f"http://127.0.0.1:{web.server_port}/ok")
    web.shutdown()
