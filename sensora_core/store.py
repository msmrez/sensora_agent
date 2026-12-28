"""The sensor's own record, in SQLite. A separate file from the v2 agent's database."""
import json
import sqlite3
import threading

from . import proof
from .keys import Key


class Store:
    """One connection shared by the sensor's own loop and every web request, so each use of it holds the lock until its
    rows are fetched. Without that, one request can get another's answer."""

    def __init__(self, file: str = "sensora_v3.db"):
        self.db, self.lock = sqlite3.connect(file, check_same_thread=False), threading.RLock()
        with self.lock, self.db:
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS readings (time INTEGER PRIMARY KEY, item TEXT NOT NULL, salt TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS hours (start INTEGER PRIMARY KEY, document TEXT NOT NULL,
                                                  fingerprint TEXT NOT NULL, batch_id TEXT);
                CREATE TABLE IF NOT EXISTS sales (txid TEXT NOT NULL, memo TEXT NOT NULL, sats INTEGER NOT NULL,
                                                  time INTEGER NOT NULL, PRIMARY KEY (txid, memo));
            """)
        if "receipt" not in [row[1] for row in self._all("PRAGMA table_info(hours)")]:
            self._write("ALTER TABLE hours ADD COLUMN receipt TEXT")

    def _all(self, query: str, *values) -> list[tuple]:
        with self.lock:
            return self.db.execute(query, values).fetchall()

    def _one(self, query: str, *values) -> tuple | None:
        rows = self._all(query + " LIMIT 1", *values)
        return rows[0] if rows else None

    def _write(self, query: str, *values) -> None:
        with self.lock, self.db:
            self.db.execute(query, values)

    def add(self, item: dict) -> None:
        start = item["time"] - item["time"] % proof.HOUR
        with self.lock:
            last = self._one("SELECT start FROM hours ORDER BY start DESC")
            if last and start <= last[0]:
                raise ValueError("this hour is already signed")
            try:
                self._write("INSERT INTO readings VALUES (?, ?, ?)", item["time"], json.dumps(item), proof.new_salt())
            except sqlite3.IntegrityError:
                raise ValueError("there is already a reading for this second") from None

    def rows(self, start: int) -> list[tuple[dict, str]]:
        return [(json.loads(item), salt) for item, salt in self._all(
            "SELECT item, salt FROM readings WHERE time >= ? AND time < ? ORDER BY time", start, start + proof.HOUR)]

    def after(self, time: int, most: int) -> list[tuple[dict, str]]:
        """The readings after a time, oldest first."""
        return [(json.loads(item), salt) for item, salt in self._all(
            "SELECT item, salt FROM readings WHERE time > ? ORDER BY time LIMIT ?", time, most)]

    def close_hours(self, sensor: Key, now: int) -> list[dict]:
        """Signs every finished hour that has readings, oldest first."""
        closed = []
        with self.lock:
            last, previous = self._one("SELECT start, fingerprint FROM hours ORDER BY start DESC") or (-1, None)
            for (start,) in self._all("SELECT DISTINCT time - time % 3600 FROM readings WHERE time < ? AND time >= ? ORDER BY 1",
                                      now - now % proof.HOUR, last + proof.HOUR if last >= 0 else 0):
                hour = proof.hour_document(sensor, start, [proof.leaf(*row) for row in self.rows(start)], previous)
                previous = proof.fingerprint(hour)
                self._write("INSERT INTO hours (start, document, fingerprint) VALUES (?, ?, ?)", start, json.dumps(hour), previous)
                closed.append(hour)
        return closed

    def hours(self, limit: int = 168) -> list[dict]:
        return [json.loads(row[0]) for row in self._all("SELECT document FROM hours ORDER BY start DESC LIMIT ?", limit)]

    def unrecorded(self) -> list[tuple[int, str]]:
        return self._all("SELECT start, fingerprint FROM hours WHERE batch_id IS NULL ORDER BY start")

    def size(self, start: int) -> int:
        """About how many bytes an hour's readings take in a delivery."""
        return self._one("SELECT COALESCE(SUM(LENGTH(item) + 100), 0) FROM readings WHERE time >= ? AND time < ?",
                         start, start + proof.HOUR)[0]

    def recorded(self, start: int, batch_id: str) -> None:
        self._write("UPDATE hours SET batch_id = ? WHERE start = ?", batch_id, start)

    def waiting(self) -> list[tuple[int, str]]:
        """Hours that were sent, but whose receipt names no transaction yet."""
        return self._all("""SELECT start, batch_id FROM hours WHERE batch_id IS NOT NULL AND
            (receipt IS NULL OR json_extract(receipt, '$.anchor.txid') IS NULL) ORDER BY start""")

    def add_receipt(self, start: int, receipt: dict) -> None:
        self._write("UPDATE hours SET receipt = ? WHERE start = ?", json.dumps(receipt), start)

    def receipt(self, start: int) -> dict | None:
        """Only once it names a transaction: before that it proves nothing."""
        row = self._one("SELECT receipt FROM hours WHERE start = ?", start)
        found = json.loads(row[0]) if row and row[0] else None
        return found if found and found["anchor"].get("txid") else None

    def last_hour(self) -> dict | None:
        row = self._one("SELECT start, fingerprint FROM hours ORDER BY start DESC")
        return {"start": row[0], "fingerprint": row[1]} if row else None

    def sample_hour(self, now: int) -> dict | None:
        """The newest hour that is a week old. A younger sensor always gives its first hour, so that asking again and
        again does not add up to a free copy of the record."""
        row = (self._one("SELECT document FROM hours WHERE start <= ? ORDER BY start DESC", now - 7 * 86400)
               or self._one("SELECT document FROM hours ORDER BY start"))
        return json.loads(row[0]) if row else None

    def closed(self, start: int, end: int) -> list[dict]:
        """The signed hours from start up to end, oldest first."""
        return [json.loads(row[0]) for row in self._all(
            "SELECT document FROM hours WHERE start >= ? AND start < ? ORDER BY start", start, end)]

    def add_sale(self, txid: str, memo: str, sats: int, now: int) -> None:
        self._write("INSERT OR IGNORE INTO sales VALUES (?, ?, ?, ?)", txid, memo, sats, now)

    def sold(self, txid: str, memo: str) -> bool:
        return self._one("SELECT 1 FROM sales WHERE txid = ? AND memo = ?", txid, memo) is not None

    def sale(self, memo: str) -> bool:
        return self._one("SELECT 1 FROM sales WHERE memo = ?", memo) is not None
