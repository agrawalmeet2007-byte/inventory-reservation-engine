import logging
import math
from threading import Event

from . import Inventory, InventoryBusy


def run_worker(engine: Inventory, stop: Event, interval: float = 1.0, batch_size: int = 100):
    """Sweep immediately, drain a backlog in batches, then wait between checks."""
    if not math.isfinite(interval) or interval <= 0:
        raise ValueError("The polling interval must be a positive, finite number.")
    while not stop.is_set():
        try:
            changed = engine.expire_due(batch_size)
            if changed == batch_size:
                continue
        except InventoryBusy as exc:
            logging.warning("%s", exc)
        stop.wait(interval)
