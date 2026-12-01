import json
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from .database import Database


class RequestConflict(ValueError):
    """A known key was reused for different data."""


class UnknownItem(LookupError):
    pass


class UnknownOrder(LookupError):
    pass


@dataclass(frozen=True)
class Receipt:
    store: str
    order_id: str
    status: str
    expires_at_ms: int | None
    reason: str | None


@dataclass(frozen=True)
class Stock:
    on_hand: int
    held: int

    @property
    def available(self) -> int:
        return self.on_hand - self.held


def _identifier(value, name):
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ValueError(f"{name} must be a nonempty string without surrounding spaces.")
    return value


def _integer(value, name, minimum=1, maximum=2**31 - 1):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{name} must be an integer between {minimum} and {maximum}.")
    return value


def _clock_ms():
    return time.time_ns() // 1_000_000


def _decision_time(db, now):
    # Once stock has been reallocated, a clock correction must never revive its old hold.
    db.execute("UPDATE decision_clock SET last_ms = ? WHERE last_ms < ?", (now, now))
    return db.execute("SELECT last_ms FROM decision_clock WHERE id = 1").fetchone()[0]


def _stock(db, store, sku, now):
    row = db.execute(
        """SELECT s.on_hand, COALESCE((
               SELECT SUM(h.quantity) FROM hold_lines h
               JOIN orders o USING (store, order_id)
               WHERE h.store = s.store AND h.sku = s.sku
                 AND o.status = 'held'
                 AND o.expires_at_ms > MAX(?, (SELECT last_ms FROM decision_clock WHERE id = 1))
           ), 0) AS held
           FROM stock s WHERE s.store = ? AND s.sku = ?""",
        (now, store, sku),
    ).fetchone()
    return Stock(**row) if row else None


def _receipt(row, now):
    status = row["status"]
    if status == "held" and row["expires_at_ms"] <= now:
        status = "expired"
    return Receipt(row["store"], row["order_id"], status, row["expires_at_ms"], row["reason"])


def _order(db, store, order_id):
    return db.execute(
        "SELECT * FROM orders WHERE store = ? AND order_id = ?", (store, order_id)
    ).fetchone()


class Inventory:
    def __init__(self, path: str | Path, *, clock_ms: Callable[[], int] = _clock_ms, timeout=5.0):
        self.database = Database(path, timeout)
        self.clock_ms = clock_ms

    def initialize(self):
        self.database.initialize()

    def open_stock(self, store: str, sku: str, quantity: int):
        """Set the opening balance once. Replaying it after a sale is harmless."""
        _identifier(store, "store")
        _identifier(sku, "SKU")
        _integer(quantity, "opening stock", minimum=0)
        with self.database.connection(write=True) as db:
            db.execute(
                """INSERT INTO stock (store, sku, opening, on_hand) VALUES (?, ?, ?, ?)
                   ON CONFLICT (store, sku) DO NOTHING""",
                (store, sku, quantity, quantity),
            )
            opening = db.execute(
                "SELECT opening FROM stock WHERE store = ? AND sku = ?", (store, sku)
            ).fetchone()["opening"]
            if opening != quantity:
                raise RequestConflict(f"{sku} already has a different opening balance at {store}.")

    def stock(self, store: str, sku: str) -> Stock:
        _identifier(store, "store")
        _identifier(sku, "SKU")
        with self.database.connection() as db:
            stock = _stock(db, store, sku, self.clock_ms())
            if stock is None:
                raise UnknownItem(f"Unknown SKU {sku} at {store}.")
            return stock

    def reserve(self, store: str, order_id: str, items: Mapping[str, int], ttl_seconds: int = 300) -> Receipt:
        _identifier(store, "store")
        _identifier(order_id, "order ID")
        _integer(ttl_seconds, "hold duration in seconds", maximum=86400)
        if not isinstance(items, Mapping) or not items:
            raise ValueError("A basket must contain at least one SKU.")
        basket = {_identifier(sku, "SKU"): _integer(qty, "quantity") for sku, qty in items.items()}
        payload = json.dumps(basket, sort_keys=True)

        with self.database.connection(write=True) as db:
            now = _decision_time(db, self.clock_ms())
            existing = _order(db, store, order_id)
            if existing:
                if existing["basket"] != payload or existing["ttl_seconds"] != ttl_seconds:
                    raise RequestConflict(f"Order {order_id} already has a different request at {store}.")
                return _receipt(existing, now)

            reason = None
            for sku in sorted(basket):
                stock = _stock(db, store, sku, now)
                if stock is None:
                    reason = f"Unknown SKU {sku} at {store}."
                    break
                if stock.available < basket[sku]:
                    reason = f"Only {stock.available} available for {sku}."
                    break

            status = "rejected" if reason else "held"
            deadline = None if reason else now + 1000 * ttl_seconds
            db.execute(
                """INSERT INTO orders (store, order_id, basket, ttl_seconds, status, expires_at_ms, reason)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (store, order_id, payload, ttl_seconds, status, deadline, reason),
            )
            if status == "held":
                db.executemany(
                    "INSERT INTO hold_lines (store, order_id, sku, quantity) VALUES (?, ?, ?, ?)",
                    ((store, order_id, sku, qty) for sku, qty in basket.items()),
                )
            return Receipt(store, order_id, status, deadline, reason)

    def confirm(self, store: str, order_id: str) -> Receipt:
        _identifier(store, "store")
        _identifier(order_id, "order ID")
        with self.database.connection(write=True) as db:
            now = _decision_time(db, self.clock_ms())
            row = _order(db, store, order_id)
            if row is None:
                raise UnknownOrder(f"Unknown order {order_id} at {store}.")
            receipt = _receipt(row, now)
            if row["status"] != "held":
                return receipt

            status = receipt.status
            if status == "held":
                lines = db.execute(
                    "SELECT sku, quantity FROM hold_lines WHERE store = ? AND order_id = ?",
                    (store, order_id),
                )
                for line in lines:
                    db.execute(
                        "UPDATE stock SET on_hand = on_hand - ? WHERE store = ? AND sku = ?",
                        (line["quantity"], store, line["sku"]),
                    )
                status = "confirmed"
            db.execute("UPDATE orders SET status = ? WHERE store = ? AND order_id = ?", (status, store, order_id))
            return Receipt(store, order_id, status, receipt.expires_at_ms, receipt.reason)

    def expire_due(self, limit: int = 100) -> int:
        """Record at most one batch of expired holds and return the number changed."""
        _integer(limit, "batch size")
        with self.database.connection(write=True) as db:
            return db.execute(
                """UPDATE orders SET status = 'expired'
                   WHERE rowid IN (
                       SELECT rowid FROM orders WHERE status = 'held' AND expires_at_ms <= ?
                       ORDER BY expires_at_ms, rowid LIMIT ?
                   )""",
                (_decision_time(db, self.clock_ms()), limit),
            ).rowcount
