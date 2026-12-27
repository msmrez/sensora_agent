"""The sensor's own record, in SQLite. A separate file from the v2 agent's database."""
import json
import sqlite3

from . import proof
from .keys import Key


class Store:
    def __init__(self, file: str = "sensora_v3.db"):
        self.db = sqlite3.connect(file, check_same_thread=False)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS readings (time INTEGER PRIMARY KEY, item TEXT NOT NULL, salt TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS hours (start INTEGER PRIMARY KEY, document TEXT NOT NULL,
                                              fingerprint TEXT NOT NULL, batch_id TEXT);
        """)

    def add(self, item: dict) -> None:
        start = item["time"] - item["time"] % proof.HOUR
        last = self.db.execute("SELECT MAX(start) FROM hours").fetchone()[0]
        if last is not None and start <= last:
            raise ValueError("this hour is already signed")
        try:
            with self.db:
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
            with self.db:
                self.db.execute("INSERT INTO hours VALUES (?, ?, ?, NULL)", (start, json.dumps(hour), previous))
            closed.append(hour)
        return closed

    def hours(self, limit: int = 168) -> list[dict]:
        found = self.db.execute("SELECT document FROM hours ORDER BY start DESC LIMIT ?", (limit,))
        return [json.loads(row[0]) for row in found]

    def unrecorded(self) -> list[tuple[int, str]]:
        return self.db.execute("SELECT start, fingerprint FROM hours WHERE batch_id IS NULL ORDER BY start").fetchall()

    def recorded(self, start: int, batch_id: str) -> None:
        with self.db:
            self.db.execute("UPDATE hours SET batch_id = ? WHERE start = ?", (batch_id, start))
