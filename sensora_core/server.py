"""What a sensor answers for free, at its own IPv6 address:

GET /v3/advert   who it is, what it offers, who owns it
GET /v3/sample   the first reading of the last signed hour, with its proof
GET /v3/hours    the signed hours of the last week: how complete the history is, but no readings

Paid readings are not connected yet; the v2 agent still does the selling.
"""
import json
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import proof
from .store import Store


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
    if path == "/v3/readings":
        return 501, {"error": "Selling is not connected to the v3 core yet."}
    return 404, {"error": "Not found."}


def make_server(host: str, port: int, advert: dict, store: Store) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        timeout = 10  # seconds; a caller that says nothing must not hold a thread

        def do_GET(self):
            status, body = answer(self.path.split("?")[0], advert, store)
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
