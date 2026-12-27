"""The sensor's own record, in SQLite. A separate file from the v2 agent's database."""
import json
import sqlite3
import threading

from . import proof
from .keys import Key


class Store:
    def __init__(self, file: str = "sensora_v3.db"):
        self.db = sqlite3.connect(file, check_same_thread=False)
        self.writing = threading.Lock()  # one write at a time: a failed one must not undo another thread's
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS readings (time INTEGER PRIMARY KEY, item TEXT NOT NULL, salt TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS hours (start INTEGER PRIMARY KEY, document TEXT NOT NULL,
                                              fingerprint TEXT NOT NULL, batch_id TEXT);
            CREATE TABLE IF NOT EXISTS sales (txid TEXT NOT NULL, memo TEXT NOT NULL, sats INTEGER NOT NULL,
                                              time INTEGER NOT NULL, PRIMARY KEY (txid, memo));
        """)

    def add(self, item: dict) -> None:
        start = item["time"] - item["time"] % proof.HOUR
        last = self.db.execute("SELECT MAX(start) FROM hours").fetchone()[0]
        if last is not None and start <= last:
            raise ValueError("this hour is already signed")
        try:
            with self.writing, self.db:
                self.db.execute("INSERT INTO readings VALUES (?, ?, ?)", (item["time"], json.dumps(item), proof.new_salt()))
        except sqlite3.IntegrityError:
            raise ValueError("there is already a reading for this second") from None

    def rows(self, start: int) -> list[tuple[dict, str]]:
        found = self.db.execute("SELECT item, salt FROM readings WHERE time >= ? AND time < ? ORDER BY time",
                                (start, start + proof.HOUR))
        return [(json.loads(item), salt) for item, salt in found]

    def close_hours(self, sensor: Key, now: int) -> list[dict]:
        """Signs every finished hour that has readings, oldest first."""
        last, previous = self.db.execute("SELECT start, fingerprint FROM hours ORDER BY start DESC").fetchone() or (-1, None)
        starts = [row[0] for row in self.db.execute(
            "SELECT DISTINCT time - time % 3600 FROM readings WHERE time < ? ORDER BY 1", (now - now % proof.HOUR,))]
        closed = []
        for start in starts:
            if start <= last:
                continue
            hour = proof.hour_document(sensor, start, [proof.leaf(*row) for row in self.rows(start)], previous)
            previous = proof.fingerprint(hour)
            with self.writing, self.db:
                self.db.execute("INSERT INTO hours VALUES (?, ?, ?, NULL)", (start, json.dumps(hour), previous))
            closed.append(hour)
        return closed

    def hours(self, limit: int = 168) -> list[dict]:
        found = self.db.execute("SELECT document FROM hours ORDER BY start DESC LIMIT ?", (limit,))
        return [json.loads(row[0]) for row in found]

    def unrecorded(self) -> list[tuple[int, str]]:
        return self.db.execute("SELECT start, fingerprint FROM hours WHERE batch_id IS NULL ORDER BY start").fetchall()

    def recorded(self, start: int, batch_id: str) -> None:
        with self.writing, self.db:
            self.db.execute("UPDATE hours SET batch_id = ? WHERE start = ?", (batch_id, start))

    def closed(self, start: int, end: int) -> list[dict]:
        """The signed hours from start up to end, oldest first."""
        found = self.db.execute("SELECT document FROM hours WHERE start >= ? AND start < ? ORDER BY start", (start, end))
        return [json.loads(row[0]) for row in found]

    def add_sale(self, txid: str, memo: str, sats: int, now: int) -> None:
        with self.writing, self.db:
            self.db.execute("INSERT OR IGNORE INTO sales VALUES (?, ?, ?, ?)", (txid, memo, sats, now))

    def sold(self, txid: str, memo: str) -> bool:
        return self.db.execute("SELECT 1 FROM sales WHERE txid = ? AND memo = ?", (txid, memo)).fetchone() is not None
