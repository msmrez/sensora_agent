"""A small JSON web server, used by the sensor and by the indexer."""
import ipaddress
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LARGEST_REQUEST = 100_000  # bytes
MOST_PER_CALLER = 16       # open connections from one address, or one IPv6 network
MOST_OPEN = 1000           # from everyone together
MOST_HERE = 256            # from this computer: a web server in front, with every buyer behind it


def _caller(place: str) -> str:
    try:
        where = ipaddress.ip_address(place.split("%")[0])
    except ValueError:
        return place
    if where.version == 6 and where.ipv4_mapped:
        where = where.ipv4_mapped
    return str(ipaddress.ip_network((where, 64), strict=False)) if where.version == 6 else str(where)


def _is_here(caller: str) -> bool:
    return caller.startswith("127.") or caller == "::/64"


class Limit:
    """So many a minute from one caller, and so many from everyone together."""

    def __init__(self, each: int, total: int):
        self.each, self.total, self.recent, self.lock = each, total, [], threading.RLock()

    def has_room(self, caller: str = "") -> bool:
        with self.lock:
            now = time.monotonic()
            self.recent = [item for item in self.recent if item[0] > now - 60]
            return len(self.recent) < self.total and (
                not caller or _is_here(caller) or sum(item[1] == caller for item in self.recent) < self.each)

    def count(self, caller: str = "") -> None:
        with self.lock:
            self.recent.append((time.monotonic(), caller))

    def allows(self, caller: str = "") -> bool:
        with self.lock:
            if not self.has_room(caller):
                return False
            self.count(caller)
            return True


def serve(host: str, port: int, get, post) -> ThreadingHTTPServer:
    """get(target, caller) and post(target, body, caller) return (status, answer)."""
    class Handler(BaseHTTPRequestHandler):
        timeout = 10  # seconds; a caller that says nothing must not hold a thread

        def _who(self) -> str:
            """A web server on this computer names its own caller last in X-Forwarded-For. From anyone else it means nothing."""
            caller, named = _caller(self.client_address[0]), self.headers.get("X-Forwarded-For")
            return _caller(named.split(",")[-1].strip()) if named and _is_here(caller) else caller

        def do_GET(self):
            self._send(*get(self.path, self._who()))

        def do_POST(self):
            try:
                size = int(self.headers.get("Content-Length", ""))
                if not 0 < size <= LARGEST_REQUEST:
                    raise ValueError
                body = json.loads(self.rfile.read(size))
            except (ValueError, RecursionError):
                return self._send(400, {"error": f"Send one JSON object of {LARGEST_REQUEST:,} bytes at most."})
            self._send(*post(self.path, body, self._who()))

        def do_OPTIONS(self):  # a page on another site asks this before it sends an order
            self.send_response(204)
            for name, value in (("Origin", "*"), ("Methods", "GET, POST"), ("Headers", "Content-Type")):
                self.send_header(f"Access-Control-Allow-{name}", value)
            self.end_headers()

        def _send(self, status: int, body: dict):
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Access-Control-Allow-Origin", "*")  # public answers, and no sign-in to misuse
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    class Server(ThreadingHTTPServer):
        address_family = socket.AF_INET6 if ":" in host else socket.AF_INET
        open_now: dict[str, int] = {}
        counting = threading.Lock()

        def verify_request(self, request, client):
            with self.counting:
                caller = _caller(client[0])
                return sum(self.open_now.values()) < MOST_OPEN and self.open_now.get(caller, 0) < (MOST_HERE if _is_here(caller) else MOST_PER_CALLER)

        def process_request(self, request, client):
            with self.counting:
                self.open_now[_caller(client[0])] = self.open_now.get(_caller(client[0]), 0) + 1
            try:
                super().process_request(request, client)
            except Exception:
                self._closed(client)
                raise

        def process_request_thread(self, request, client):
            try:
                super().process_request_thread(request, client)
            finally:
                self._closed(client)

        def _closed(self, client):
            with self.counting:
                left = self.open_now.pop(_caller(client[0]), 1) - 1
                if left > 0:
                    self.open_now[_caller(client[0])] = left

        def handle_error(self, request, client):
            pass  # a caller who hangs up is not our error

    return Server((host, port), Handler)
