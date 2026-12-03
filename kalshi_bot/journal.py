"""Durable intent journal and recoverable, append-only CSV mirror."""

import csv
import json
import os
import sqlite3
import uuid
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path

from .models import utcnow

COLUMNS = ("event_id", "timestamp", "scope", "event", "order_id", "ticker", "side",
           "price", "qty", "cost", "fee", "pnl", "reason")


@contextmanager
def process_lock(directory: Path):
    """OS lock, automatically released on crash; one journal writer at a time."""
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "bot.lock").open("a+b") as handle:
        handle.seek(0, 2)
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise RuntimeError("Another bot command is using this journal") from None
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


class Journal:
    def __init__(self, directory: Path, scope: str):
        directory.mkdir(parents=True, exist_ok=True)
        self.csv_path = directory / "trades.csv"
        self.scope = scope
        self.db = sqlite3.connect(directory / "trades.sqlite3")
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS events (
                event_id TEXT PRIMARY KEY, timestamp TEXT NOT NULL, scope TEXT NOT NULL,
                event TEXT NOT NULL, order_id TEXT NOT NULL, ticker TEXT NOT NULL,
                side TEXT NOT NULL, price TEXT NOT NULL, qty TEXT NOT NULL,
                cost TEXT NOT NULL, fee TEXT NOT NULL, pnl TEXT NOT NULL, reason TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS state (
                scope TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL,
                PRIMARY KEY(scope,key)
            );
            CREATE TABLE IF NOT EXISTS intents (
                scope TEXT NOT NULL, client_id TEXT NOT NULL, order_id TEXT,
                ticker TEXT NOT NULL, intent TEXT NOT NULL, reserve TEXT NOT NULL,
                created_at TEXT NOT NULL, status TEXT NOT NULL,
                PRIMARY KEY(scope,client_id)
            );
        """)
        self.sync_csv()

    def close(self):
        self.db.close()

    def get(self, key: str, scope: str | None = None):
        row = self.db.execute("SELECT value FROM state WHERE scope=? AND key=?",
                              (scope or self.scope, key)).fetchone()
        return json.loads(row[0]) if row else None

    def set(self, key: str, value):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO state VALUES (?,?,?)",
                            (self.scope, key, json.dumps(value)))

    def record(self, event_id: str, event: str, *, timestamp=None, order_id="", ticker="",
               side="", price=0, qty=0, cost=0, fee=0, pnl=0, reason=""):
        values = (self.scope + ":" + event_id, timestamp or utcnow().isoformat(), self.scope,
                  event, order_id, ticker, side, str(price), str(qty), str(cost), str(fee),
                  str(pnl), reason)
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO events VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", values)
        self.sync_csv()

    def proposals(self, intents):
        # Keep the existing append-only CSV schema. Structured forecast metadata
        # lives in the reason JSON; price is also retained in the price column.
        cycle = uuid.uuid4().hex
        for index, intent in enumerate(intents):
            self.record(f"proposal:{cycle}:{index}", "proposal", ticker=intent.ticker,
                        side=intent.side, price=intent.price, qty=intent.qty,
                        reason=json.dumps({"provider": intent.provider,
                                           "model_probability": str(intent.model_probability),
                                           "ask": str(intent.price), "edge": str(intent.edge),
                                           "reason": intent.reason}))

    def sync_csv(self):
        # SQLite is authoritative. An interrupted append is detected, never overwritten.
        rows = self.db.execute("SELECT * FROM events ORDER BY rowid").fetchall()
        seen = set()
        expected = {row["event_id"]: dict(row) for row in rows}
        if self.csv_path.exists() and self.csv_path.stat().st_size:
            with self.csv_path.open(newline="", encoding="utf-8") as handle:
                reader = csv.DictReader(handle)
                if reader.fieldnames != list(COLUMNS):
                    raise RuntimeError("CSV header is invalid; inspect journal before trading")
                for row in reader:
                    key = row.get("event_id")
                    if key in seen or expected.get(key) != row:
                        raise RuntimeError("CSV/SQLite mismatch; inspect journal before trading")
                    seen.add(key)
        missing = [row for row in rows if row["event_id"] not in seen]
        empty = not self.csv_path.exists() or self.csv_path.stat().st_size == 0
        if empty or missing:
            with self.csv_path.open("a", newline="", encoding="utf-8") as handle:
                writer = csv.DictWriter(handle, fieldnames=COLUMNS)
                if empty:
                    writer.writeheader()
                writer.writerows(dict(row) for row in missing)
                handle.flush()
                os.fsync(handle.fileno())

    def reserve(self, client_id, intent, amount, status):
        with self.db:
            self.db.execute("INSERT INTO intents VALUES (?,?,?,?,?,?,?,?)",
                            (self.scope, client_id, None, intent.ticker, intent.model_dump_json(),
                             str(amount), utcnow().isoformat(), status))

    def update_intent(self, client_id, status, order_id=None, release=False):
        with self.db:
            self.db.execute("""UPDATE intents SET status=?, order_id=COALESCE(?,order_id),
                            reserve=CASE WHEN ? THEN '0' ELSE reserve END
                            WHERE scope=? AND client_id=?""",
                            (status, order_id, release, self.scope, client_id))

    def intents(self, scope: str | None = None):
        return self.db.execute("SELECT * FROM intents WHERE scope=?", (scope or self.scope,)).fetchall()

    def reservations(self, scope: str | None = None):
        rows = [r for r in self.intents(scope) if Decimal(r["reserve"]) > 0]
        return sum((Decimal(r["reserve"]) for r in rows), Decimal(0)), frozenset(r["ticker"] for r in rows)

    def summary(self, scope: str | None = None):
        scope = scope or self.scope
        events = self.db.execute("SELECT event,pnl FROM events WHERE scope=?", (scope,)).fetchall()
        state = self.get("governor", scope)
        return {"scope": scope, "events": len(events),
                "settled_net_pnl_usd": str(sum((Decimal(r["pnl"]) for r in events
                                                if r["event"] == "closed"), Decimal(0))),
                "observed_account_pnl_usd": (str(Decimal(state["last_equity"]) -
                                                  Decimal(state["initial_equity"])) if state else None),
                "daily_pnl_usd": state["daily_pnl"] if state else None,
                "last_snapshot": self.get("snapshot", scope),
                "reserved_usd": str(self.reservations(scope)[0]),
                "note": "Dry-run proposals are not fills. Account P&L is since first observation; transfers affect it."}
