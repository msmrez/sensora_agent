"""Payment by exact amount, for a wallet that can only send a sum to an address.

Such a wallet cannot add a quote's memo. So each buyer is asked for a slightly different sum: the price plus 1 to MOST_EXTRA
satoshis. The sensor looks for that sum at the owner's address itself, on the blockchain. The wallet tells it nothing.

What makes one payment count for one buyer:
- a sum is given to one buyer at a time, and stays theirs for HOLD seconds after the last time to pay;
- a payment counts for the buyer who had that sum when the payment was first seen here;
- a payment that was already there when a sum was given never counts for it, and neither does one that comes after HOLD;
- only the exact sum counts, and never a payment that has a quote's memo.

Every sensor that is paid at one address must share one book, or one payment could count at two of them. `serve` does so.
Sensors on different computers need an address each. The address must be used for nothing else: anyone could hold a sum on the
day that other money of that sum comes in.

Looking takes time and the services may be slow, so it happens in threads of its own: one lists what is new, one reads it. A
buyer's request waits a few seconds at most, and asks again. While anyone may still pay, `watch` looks without being asked.
"""
import concurrent.futures
import secrets
import sqlite3
import sys
import threading
import time as clock

from . import payments, web

MOST_EXTRA = 999   # satoshis, about $0.0001 in November 2026
NEAR = 50          # of the free sums, the lowest so many are picked from
HOLD = 3600        # seconds that a sum stays with its buyer after the last time to pay
KEPT = 8 * 86400   # seconds; after that an unpaid sum and an old payment are forgotten
BLOCK_SLACK = 7200  # seconds that a block's own time may be behind
EACH_LOOK = 40     # payments that are read in one go
AT_ONCE = 5        # of them at the same time
PATIENCE = 5       # tries before a payment that can't be read or settled waits longer and longer for the next one
STUCK = 90         # seconds; after that a thread that never ended is left behind and a new one may start
GIVEN_A_MINUTE = 12  # so nobody can take all sums: 12 a minute, for 75 minutes, is fewer than MOST_EXTRA


class Full(Exception):
    """Every sum near this price is taken."""


class _State:
    """The looks at one address, by the time each one began."""

    def __init__(self):
        self.listing = self.reading = self.listed = self.matched = self.failed = -1e9


class Book:
    """Which buyer was given which sum, and what has arrived. `file` may be shared by several sensors in one process."""

    def __init__(self, file: str = "amounts.db", recent=payments.recent, look_up=payments.look_up, pause: float = 5):
        self.recent, self.look_up, self.pause, self.states = recent, look_up, pause, {}
        self.db, self.lock = sqlite3.connect(file, check_same_thread=False), threading.RLock()
        self.news, self.limit = threading.Condition(), web.Limit(GIVEN_A_MINUTE, GIVEN_A_MINUTE)
        with self.lock, self.db:
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS steps (step INTEGER PRIMARY KEY AUTOINCREMENT);
                CREATE TABLE IF NOT EXISTS given (step INTEGER PRIMARY KEY, address TEXT NOT NULL, sats INTEGER NOT NULL,
                    memo TEXT NOT NULL UNIQUE, time INTEGER NOT NULL, until INTEGER NOT NULL, txid TEXT);
                CREATE INDEX IF NOT EXISTS sums ON given (address, sats);
                CREATE TABLE IF NOT EXISTS arrived (address TEXT NOT NULL, txid TEXT NOT NULL, step INTEGER NOT NULL, hint INTEGER,
                    time INTEGER NOT NULL, tries INTEGER NOT NULL DEFAULT 0, due INTEGER NOT NULL DEFAULT 0,
                    done INTEGER NOT NULL, PRIMARY KEY (address, txid));
            """)

    def _step(self) -> int:
        """One count for both tables, so it is always known which came first."""
        return self.db.execute("INSERT INTO steps DEFAULT VALUES").lastrowid

    def refresh(self, address: str, now: int, wait: float, memo: str | None = None) -> bool:
        """Has the address looked at, unless that was done in the last `pause` seconds. With a memo, it waits until that quote
        is paid or everything is read; without one, until all that is there has been noted. False when that took longer than
        `wait`; the look goes on. Raises Unreachable."""
        asked = clock.monotonic()
        with self.news:
            state = self.states.setdefault(address, _State())
            while True:
                if (state.listed if memo is None else state.matched) >= asked - self.pause or memo and self.paid(memo):
                    return True
                if state.failed >= asked - self.pause:
                    raise payments.Unreachable
                if state.listed < asked - self.pause:
                    self._start(state, "listing", self._list, address, now)
                elif memo is not None:
                    self._start(state, "reading", self._read, address, now)
                left = asked + wait - clock.monotonic()
                if left <= 0:
                    return False
                self.news.wait(left)

    def watch(self, every: float = 180) -> None:
        """Looks while anyone may still pay, also when no buyer asks: a payment must be noted while its sum is still theirs."""
        def work() -> None:
            while True:
                clock.sleep(every)
                try:
                    self.look_for_all(int(clock.time()))
                except Exception as error:  # this thread must live on
                    print(f"Looking for payments failed: {type(error).__name__}: {error}", file=sys.stderr, flush=True)
        threading.Thread(target=work, daemon=True).start()

    def look_for_all(self, now: int) -> None:
        with self.lock:
            open_ = self.db.execute("SELECT DISTINCT address FROM given WHERE txid IS NULL AND until > ?", (now - BLOCK_SLACK,)).fetchall()
        for (address,) in open_:
            try:
                self.refresh(address, now, 30, memo="any")
            except payments.Unreachable:
                pass

    def _start(self, state: _State, kind: str, work, address: str, now: int) -> None:
        """One thread of each kind for an address. The caller holds `news`."""
        if getattr(state, kind) < clock.monotonic() - STUCK:
            began = clock.monotonic()
            setattr(state, kind, began)

            def run() -> None:
                changes = {}
                try:
                    changes = work(address, now, state, began)
                except payments.Unreachable:
                    changes = {"failed": began}
                except Exception as error:  # a thread of its own has nobody else to tell
                    print(f"Looking for payments failed: {type(error).__name__}: {error}", file=sys.stderr, flush=True)
                    changes = {"failed": began}
                finally:
                    with self.news:
                        for name, value in changes.items():
                            setattr(state, name, max(value, getattr(state, name)))
                        if getattr(state, kind) == began:
                            setattr(state, kind, -1e9)
                        self.news.notify_all()
            threading.Thread(target=run, name=f"look {kind}", daemon=True).start()

    def _list(self, address: str, now: int, state: _State, began: float) -> dict:
        self.note(address, now)
        return {"listed": began}

    def _read(self, address: str, now: int, state: _State, began: float) -> dict:
        listed = state.listed
        self.match(address, now)
        return {"matched": listed}

    def note(self, address: str, now: int) -> None:
        """Writes down what is new at the address. Raises Unreachable when no service answers."""
        found = self.recent(address)
        with self.lock, self.db:
            waiting = self.db.execute("SELECT 1 FROM given WHERE address = ? AND txid IS NULL LIMIT 1", (address,)).fetchone()
            for txid, hint in found.items():
                if not self.db.execute("SELECT 1 FROM arrived WHERE address = ? AND txid = ?", (address, txid)).fetchone():
                    self.db.execute("INSERT INTO arrived (address, txid, step, hint, time, done) VALUES (?, ?, ?, ?, ?, ?)",
                                    (address, txid, self._step(), hint, now, 0 if waiting else 1))
            self.db.execute("UPDATE arrived SET done = 1 WHERE done = 0 AND time < ?", (now - KEPT,))

    def match(self, address: str, now: int) -> None:
        """Reads the new payments, those that seem to be of a waiting sum first, and finds whose they are."""
        with self.lock:
            todo = self.db.execute("""SELECT txid, step, time FROM arrived WHERE address = ? AND done = 0 AND due <= ? ORDER BY COALESCE(
                hint IN (SELECT sats FROM given WHERE address = ? AND txid IS NULL), 0) DESC, tries, step LIMIT ?""",
                                   (address, now, address, EACH_LOOK)).fetchall()

        def read(item: tuple[str, int, int]) -> None:
            txid, step, time = item
            try:
                raw, mined = self.look_up(txid)
            except (payments.Unreachable, *payments.BROKEN):
                raw, mined = None, False
            with self.lock, self.db:
                sums = payments.plain_sums(raw, address) if raw is not None else set()
                done = raw is not None and all([self._settle(address, txid, sats, step, time, mined) for sats in sums])
                self.db.execute("""UPDATE arrived SET done = ?, due = CASE WHEN tries < ? THEN 0 ELSE ? + MIN(10 << (tries - ?), 3600) END,
                    tries = MIN(tries + 1, 20) WHERE address = ? AND txid = ?""", (int(done), PATIENCE, now, PATIENCE, address, txid))
            with self.news:
                self.news.notify_all()
        with concurrent.futures.ThreadPoolExecutor(AT_ONCE) as readers:
            list(readers.map(read, todo))

    def _settle(self, address: str, txid: str, sats: int, step: int, time: int, mined) -> bool:
        """False when it isn't certain yet whether this payment counts, so that it is looked at again."""
        row = self.db.execute("SELECT step, time, until, txid FROM given WHERE address = ? AND sats = ? AND step < ? ORDER BY step DESC LIMIT 1",
                              (address, sats, step)).fetchone()
        if not row or row[3] is not None:
            return True
        block = mined if type(mined) is int else None  # the time of its block, when that is known
        if block is not None and block < row[1] - BLOCK_SLACK:
            return False  # older than the quote, or a service has its time wrong
        if time > row[2] and (block is None or block > row[2]):
            return block is not None  # seen too late; its block may still show that it was in time
        self.db.execute("UPDATE given SET txid = ? WHERE step = ?", (txid, row[0]))
        return True

    def give(self, address: str, price: int, pay_before: int, now: int, sign) -> dict:
        """Picks a free sum. `sign(sats)` returns the signed quote and its memo. Call `refresh` first."""
        with self.lock, self.db:
            self.db.execute("DELETE FROM given WHERE txid IS NULL AND until < ?", (now - KEPT,))
            taken = dict(self.db.execute("""SELECT sats, MAX(until) FROM given WHERE address = ? AND sats > ? AND sats <= ?
                                            GROUP BY sats""", (address, price, price + MOST_EXTRA)))
            sums = range(price + 1, price + MOST_EXTRA + 1)
            free = [sats for sats in sums if sats not in taken] or [sats for sats in sums if taken[sats] < now]
            if not free:
                raise Full
            sats = secrets.choice(free[:NEAR])  # close to the price
            quote, memo = sign(sats)
            self.db.execute("INSERT INTO given (step, address, sats, memo, time, until) VALUES (?, ?, ?, ?, ?, ?)",
                            (self._step(), address, sats, memo, now, pay_before + HOLD))
            return quote

    def paid(self, memo: str) -> str | None:
        """The transaction that paid the sum of this quote."""
        with self.lock:
            row = self.db.execute("SELECT txid FROM given WHERE memo = ?", (memo,)).fetchone()
        return row[0] if row else None
