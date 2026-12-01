import argparse
import json
import signal
import sqlite3
import sys
from dataclasses import asdict
from threading import Event

from . import Inventory, InventoryBusy, UnknownItem, UnknownOrder
from .worker import run_worker


def parse_basket(pairs):
    basket = {}
    for pair in pairs:
        sku, sep, quantity = pair.rpartition("=")
        if not sep or not sku:
            raise ValueError(f"Use SKU=QUANTITY for each item, got {pair!r}.")
        if sku in basket:
            raise ValueError(f"List {sku} once with its total quantity.")
        basket[sku] = int(quantity)
    return basket


def main(argv=None):
    parser = argparse.ArgumentParser(description="Reserve stock for a supermarket order.")
    parser.add_argument("--db", default="shop.sqlite3", help="Database file (default: shop.sqlite3)")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="Create the database tables.")
    opening = commands.add_parser("open-stock", help="Record a store's opening balance.")
    opening.add_argument("store")
    opening.add_argument("sku")
    opening.add_argument("quantity", type=int)
    stock = commands.add_parser("stock", help="Show units on hand, held and available.")
    stock.add_argument("store")
    stock.add_argument("sku")
    reserve = commands.add_parser("reserve", help="Hold every item in a basket together.")
    reserve.add_argument("store")
    reserve.add_argument("order_id")
    reserve.add_argument("items", nargs="+", metavar="SKU=QUANTITY")
    reserve.add_argument("--ttl", type=int, default=300, help="Hold duration in seconds.")
    confirm = commands.add_parser("confirm", help="Complete checkout for a held order.")
    confirm.add_argument("store")
    confirm.add_argument("order_id")
    worker = commands.add_parser("worker", help="Release expired holds until stopped.")
    worker.add_argument("--interval", type=float, default=1.0, help="Seconds between checks.")
    args = parser.parse_args(argv)

    try:
        engine = Inventory(args.db)
        if args.command == "init":
            engine.initialize()
        elif args.command == "open-stock":
            engine.open_stock(args.store, args.sku, args.quantity)
        elif args.command == "stock":
            balance = engine.stock(args.store, args.sku)
            print(json.dumps({**asdict(balance), "available": balance.available}))
        elif args.command in ("reserve", "confirm"):
            if args.command == "reserve":
                receipt = engine.reserve(args.store, args.order_id, parse_basket(args.items), args.ttl)
            else:
                receipt = engine.confirm(args.store, args.order_id)
            print(json.dumps(asdict(receipt)))
            if receipt.status in ("rejected", "expired"):
                return 1
        elif args.command == "worker":
            stop = Event()
            for sig in (signal.SIGINT, signal.SIGTERM):
                signal.signal(sig, lambda *_: stop.set())
            run_worker(engine, stop, args.interval)
    except InventoryBusy as exc:
        print(exc, file=sys.stderr)
        return 75
    except (ValueError, UnknownItem, UnknownOrder, sqlite3.Error) as exc:
        print(exc, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
