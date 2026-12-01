import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path


class InventoryBusy(Exception):
    """A competing transaction held the lock too long. Retry the same request."""


class Database:
    def __init__(self, path: str | Path, timeout: float = 5.0):
        if str(path) in ("", ":memory:"):
            raise ValueError("Choose a database file that tills and the worker can share.")
        self.path = path
        self.timeout = timeout

    @contextmanager
    def connection(self, *, write=False):
        try:
            with closing(sqlite3.connect(self.path, timeout=self.timeout)) as db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA foreign_keys = ON")
                with db:
                    if write:
                        db.execute("BEGIN IMMEDIATE")
                    yield db
        except sqlite3.OperationalError as exc:
            error_code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
            if error_code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise InventoryBusy("Inventory is busy. Retry the same request.") from exc
            raise

    def initialize(self):
        schema = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
        with self.connection() as db:
            db.executescript("BEGIN IMMEDIATE;\n" + schema)
