"""What a sensor answers at its own IPv6 address.

Free:
GET /v3/advert   who it is, what it offers, who owns it
GET /v3/sample   the first reading of the last signed hour, with its proof
GET /v3/hours    the signed hours of the last week: how complete the history is, but no readings

Paid, when the settings name a price (see selling.py for the steps):
POST /v3/quote     a signed order -> a signed price, where to pay and the memo
POST /v3/readings  {"quote", "claim", "page"} -> the readings, once the payment is found
"""
import json
import socket
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import proof, selling
from .documents import Refused
from .store import Store

LARGEST_REQUEST = 20_000  # bytes


def answer(path: str, advert: dict, store: Store) -> tuple[int, dict]:
    if path == "/v3/advert":
        return 200, advert
    if path == "/v3/hours":
        return 200, {"hours": store.hours()}
    if path == "/v3/sample":
        last = store.hours(1)
        if not last:
            return 404, {"error": "No signed hour yet. The first sample comes when the current hour ends."}
        return 200, proof.bundle(last[0], store.rows(last[0]["start"]), [0])
    return 404, {"error": "Not found."}


def answer_post(path: str, body: dict, seller: selling.Seller | None, now: int) -> tuple[int, dict]:
    if path not in ("/v3/quote", "/v3/readings"):
        return 404, {"error": "Not found."}
    if seller is None:
        return 404, {"error": "This sensor sells nothing."}
    try:
        if path == "/v3/quote":
            quote = seller.quote(body, now)
            return 200, {"quote": quote, "memo": selling.memo(quote)}
        return 200, seller.collect(body.get("quote"), body.get("claim"), body.get("page", 0), now)
    except selling.NotYet as reason:
        return reason.status, {"error": str(reason)}
    except Refused as reason:
        return 400, {"error": str(reason)}
    except (AttributeError, KeyError, TypeError, ValueError):
        return 400, {"error": "The request is not in the right form."}


def make_server(host: str, port: int, advert: dict, store: Store, seller: selling.Seller | None = None) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        timeout = 10  # seconds; a caller that says nothing must not hold a thread

        def do_GET(self):
            self._send(*answer(self.path.split("?")[0], advert, store))

        def do_POST(self):
            try:
                size = int(self.headers.get("Content-Length", ""))
                if not 0 < size <= LARGEST_REQUEST:
                    raise ValueError
                body = json.loads(self.rfile.read(size))
            except (ValueError, RecursionError):
                return self._send(400, {"error": "Send one JSON object of 20,000 bytes at most."})
            self._send(*answer_post(self.path.split("?")[0], body, seller, int(time.time())))

        def _send(self, status: int, body: dict):
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    class Server(ThreadingHTTPServer):
        address_family = socket.AF_INET6 if ":" in host else socket.AF_INET

    return Server((host, port), Handler)
