CREATE TABLE IF NOT EXISTS decision_clock (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    last_ms INTEGER NOT NULL
);
INSERT OR IGNORE INTO decision_clock (id, last_ms) VALUES (1, 0);

CREATE TABLE IF NOT EXISTS stock (
    store TEXT NOT NULL,
    sku TEXT NOT NULL,
    opening INTEGER NOT NULL CHECK (opening >= 0),
    on_hand INTEGER NOT NULL CHECK (on_hand BETWEEN 0 AND opening),
    PRIMARY KEY (store, sku)
);

CREATE TABLE IF NOT EXISTS orders (
    store TEXT NOT NULL,
    order_id TEXT NOT NULL,
    basket TEXT NOT NULL,
    ttl_seconds INTEGER NOT NULL CHECK (ttl_seconds > 0),
    status TEXT NOT NULL CHECK (status IN ('held', 'confirmed', 'expired', 'rejected')),
    expires_at_ms INTEGER,
    reason TEXT,
    PRIMARY KEY (store, order_id),
    CHECK ((status = 'rejected') = (reason IS NOT NULL)),
    CHECK ((status = 'rejected') = (expires_at_ms IS NULL))
);

CREATE TABLE IF NOT EXISTS hold_lines (
    store TEXT NOT NULL,
    order_id TEXT NOT NULL,
    sku TEXT NOT NULL,
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    PRIMARY KEY (store, order_id, sku),
    FOREIGN KEY (store, sku) REFERENCES stock (store, sku),
    FOREIGN KEY (store, order_id) REFERENCES orders (store, order_id)
);

CREATE INDEX IF NOT EXISTS holds_by_item ON hold_lines (store, sku);
CREATE INDEX IF NOT EXISTS orders_due ON orders (expires_at_ms) WHERE status = 'held';
