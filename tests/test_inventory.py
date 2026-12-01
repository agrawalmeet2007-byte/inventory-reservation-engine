import multiprocessing
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from inventory import Inventory, InventoryBusy, RequestConflict, Stock, UnknownOrder


def reserve_in_till(db_path, till_number, ready, replies):
    shop = Inventory(db_path)
    items = {"milk": 2, "rice": 1} if till_number % 2 else {"rice": 1, "milk": 2}
    ready.wait(timeout=15)
    receipt = shop.reserve("park", str(till_number), items)
    replies.put(receipt.status)


class InventoryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "shop.sqlite3"
        self.now = 1_800_000_000_000
        self.shop = Inventory(self.path, clock_ms=lambda: self.now)
        self.shop.initialize()
        self.shop.open_stock("park", "milk", 8)

    def race(self, count, action):
        gate = threading.Barrier(count)

        def at_counter(index):
            gate.wait(timeout=10)
            return action(index)

        with ThreadPoolExecutor(max_workers=count) as pool:
            return list(pool.map(at_counter, range(count)))

    def scalar(self, sql):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute(sql).fetchone()[0]

    def test_24_orders_compete_for_8_cartons(self):
        results = self.race(24, lambda i: self.shop.reserve("park", str(i), {"milk": 1}))
        self.assertEqual(sum(r.status == "held" for r in results), 8)
        self.assertEqual(sum(r.status == "rejected" for r in results), 16)
        self.assertEqual(self.scalar("SELECT SUM(quantity) FROM hold_lines"), 8)
        self.assertEqual(self.shop.stock("park", "milk").available, 0)

    def test_separate_till_processes_compete_for_two_item_baskets(self):
        self.shop.open_stock("park", "rice", 3)
        ctx = multiprocessing.get_context("spawn")
        ready = ctx.Barrier(6)
        replies = ctx.Queue()
        tills = [ctx.Process(target=reserve_in_till, args=(self.path, i, ready, replies)) for i in range(6)]
        try:
            for till in tills:
                till.start()
            outcomes = [replies.get(timeout=20) for _ in tills]
            self.assertCountEqual(outcomes, ["held"] * 3 + ["rejected"] * 3)
            for till in tills:
                till.join(timeout=5)
                self.assertEqual(till.exitcode, 0)
        finally:
            for till in tills:
                if till.is_alive():
                    till.terminate()
                    till.join(timeout=5)
            replies.close()
        current = Inventory(self.path)
        self.assertEqual(current.stock("park", "milk"), Stock(8, 6))
        self.assertEqual(current.stock("park", "rice"), Stock(3, 3))

    def test_parallel_retries_create_one_hold(self):
        results = self.race(12, lambda _: self.shop.reserve("park", "a", {"milk": 3}))
        self.assertEqual(len(set(results)), 1)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM orders"), 1)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM hold_lines"), 1)
        self.assertEqual(self.shop.stock("park", "milk").available, 5)

    def test_lost_reply_can_be_replayed_after_restart(self):
        self.shop.open_stock("park", "rice", 3)
        original = self.shop.reserve("park", "a", {"milk": 2, "rice": 1})
        restarted = Inventory(self.path, clock_ms=lambda: self.now + 2000)
        replay = restarted.reserve("park", "a", {"rice": 1, "milk": 2})
        self.assertEqual(original, replay)
        self.assertEqual(restarted.stock("park", "milk"), Stock(on_hand=8, held=2))

    def test_changed_order_or_duration_conflicts(self):
        self.shop.reserve("park", "a", {"milk": 1})
        with self.assertRaises(RequestConflict):
            self.shop.reserve("park", "a", {"milk": 2})
        with self.assertRaises(RequestConflict):
            self.shop.reserve("park", "a", {"milk": 1}, ttl_seconds=2)
        self.assertEqual(self.shop.stock("park", "milk").held, 1)

    def test_two_versions_of_an_order_race(self):
        def submit(qty):
            try:
                return self.shop.reserve("park", "a", {"milk": qty + 1}).status
            except RequestConflict:
                return "conflict"

        self.assertCountEqual(self.race(2, submit), ["held", "conflict"])
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM hold_lines"), 1)

    def test_short_basket_holds_nothing_and_stays_rejected(self):
        self.shop.open_stock("park", "rice", 1)
        self.shop.reserve("park", "early", {"rice": 1}, ttl_seconds=1)
        basket = {"milk": 2, "rice": 1}
        decision = self.shop.reserve("park", "late", basket)
        self.assertEqual(decision.status, "rejected")
        self.assertEqual(self.shop.stock("park", "milk").held, 0)
        self.now += 1000
        self.assertEqual(self.shop.reserve("park", "late", basket), decision)
        self.assertEqual(self.shop.reserve("park", "new", basket).status, "held")

    def test_unknown_item_rejects_the_whole_basket(self):
        result = self.shop.reserve("park", "a", {"milk": 4, "tea": 1})
        self.assertEqual(result.status, "rejected")
        self.assertIn("tea", result.reason)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM hold_lines"), 0)

    def test_two_stores_can_use_the_same_sku_and_order_id(self):
        self.shop.open_stock("lake", "milk", 1)
        self.shop.reserve("park", "a", {"milk": 8})
        self.assertEqual(self.shop.reserve("lake", "a", {"milk": 1}).status, "held")
        self.assertEqual(self.shop.stock("lake", "milk"), Stock(1, 1))

    def test_deadline_frees_stock_even_before_the_worker_runs(self):
        first = self.shop.reserve("park", "early", {"milk": 8}, ttl_seconds=2)
        self.now = first.expires_at_ms - 1
        self.assertEqual(self.shop.stock("park", "milk").available, 0)
        self.now += 1
        self.assertEqual(self.shop.stock("park", "milk").available, 8)
        self.assertEqual(self.shop.reserve("park", "late", {"milk": 8}).status, "held")
        self.assertEqual(self.shop.confirm("park", "early").status, "expired")
        self.assertEqual(self.shop.stock("park", "milk"), Stock(8, 8))

    def test_clock_correction_cannot_revive_a_reallocated_hold(self):
        self.shop.reserve("park", "early", {"milk": 8}, ttl_seconds=1)
        self.now += 1000
        self.shop.reserve("park", "late", {"milk": 8})
        self.now -= 500
        self.assertEqual(self.shop.stock("park", "milk").available, 0)
        self.assertEqual(self.shop.confirm("park", "early").status, "expired")

    def test_parallel_checkouts_deduct_each_item_once(self):
        self.shop.open_stock("park", "rice", 4)
        self.shop.reserve("park", "a", {"milk": 2, "rice": 3})
        results = self.race(10, lambda _: self.shop.confirm("park", "a"))
        self.assertTrue(all(r.status == "confirmed" for r in results))
        self.shop.open_stock("park", "milk", 8)
        self.assertEqual(self.shop.stock("park", "milk"), Stock(6, 0))
        self.assertEqual(self.shop.stock("park", "rice"), Stock(1, 0))
        self.now += 400_000
        self.assertEqual(self.shop.expire_due(), 0)
        self.assertEqual(self.shop.reserve("park", "a", {"rice": 3, "milk": 2}).status, "confirmed")

    def test_parallel_sweepers_release_each_due_hold_once(self):
        for i in range(7):
            self.shop.reserve("park", str(i), {"milk": 1}, ttl_seconds=1)
        self.shop.reserve("park", "still-live", {"milk": 1})
        self.now += 1000
        counts = self.race(4, lambda _: self.shop.expire_due(limit=2))
        self.assertEqual(sum(counts), 7)
        self.assertLessEqual(max(counts), 2)
        self.assertEqual(self.shop.expire_due(), 0)
        self.assertEqual(self.shop.stock("park", "milk"), Stock(8, 1))
        self.assertEqual(self.shop.reserve("park", "0", {"milk": 1}, ttl_seconds=1).status, "expired")

    def test_worker_and_checkout_race_at_the_deadline(self):
        first = self.shop.reserve("park", "a", {"milk": 8}, ttl_seconds=1)
        self.now = first.expires_at_ms
        actions = [lambda: self.shop.confirm("park", "a").status, self.shop.expire_due]
        checkout, swept = self.race(2, lambda i: actions[i]())
        self.assertEqual(checkout, "expired")
        self.assertIn(swept, (0, 1))
        self.assertEqual(self.shop.stock("park", "milk"), Stock(8, 0))

    def test_worker_process_marks_stale_orders_without_clients(self):
        # An order with a historical deadline is already due on the worker's real clock.
        old = Inventory(self.path, clock_ms=lambda: 1_000)
        old.reserve("park", "offline", {"milk": 1}, ttl_seconds=1)
        worker = subprocess.Popen(
            [sys.executable, "-m", "inventory", "--db", str(self.path), "worker", "--interval", "0.05"],
            cwd=Path(__file__).resolve().parents[1],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
        )
        try:
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                status = self.scalar("SELECT status FROM orders WHERE order_id = 'offline'")
                if status == "expired" or worker.poll() is not None:
                    break
                time.sleep(0.02)
            self.assertEqual(status, "expired")
        finally:
            worker.terminate()
            _, errors = worker.communicate(timeout=5)
        if sys.platform != "win32":
            self.assertEqual(worker.returncode, 0, errors)

    def test_lock_timeout_can_be_retried(self):
        impatient = Inventory(self.path, timeout=0)
        with closing(sqlite3.connect(self.path)) as other:
            other.execute("BEGIN IMMEDIATE")
            with self.assertRaises(InventoryBusy):
                impatient.reserve("park", "a", {"milk": 2})
            other.rollback()
        self.assertEqual(impatient.reserve("park", "a", {"milk": 2}).status, "held")
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM orders"), 1)

    def test_invalid_inputs_leave_stock_untouched(self):
        for basket in [{}, {"milk": 0}, {"milk": -2}, {"milk": 1.5}, {"milk": True}, {" ": 1}]:
            with self.subTest(basket=basket), self.assertRaises(ValueError):
                self.shop.reserve("park", "bad", basket)
        for seconds in (0, -1, 86401, True):
            with self.subTest(seconds=seconds), self.assertRaises(ValueError):
                self.shop.reserve("park", "bad", {"milk": 1}, ttl_seconds=seconds)
        with self.assertRaises(UnknownOrder):
            self.shop.confirm("park", "missing")
        with self.assertRaises(RequestConflict):
            self.shop.open_stock("park", "milk", 9)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM orders"), 0)
        self.assertEqual(self.shop.stock("park", "milk"), Stock(8, 0))

    def test_failed_line_insert_rolls_back_the_order(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("""CREATE TRIGGER simulate_failure BEFORE INSERT ON hold_lines
                          BEGIN SELECT RAISE(ABORT, 'simulated failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.shop.reserve("park", "a", {"milk": 1})
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM orders"), 0)
        self.assertEqual(self.shop.stock("park", "milk"), Stock(8, 0))
