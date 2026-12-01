# Design note

If two tills ask for the last carton of milk, only one order can have it. A till that loses its connection just after that decision also needs a way to find out what happened. Those two cases shape the design.

## What goes in the database

| Table | Key | What it records |
| --- | --- | --- |
| stock | Store, SKU | Opening quantity and units still on the shelf, including units on hold. |
| orders | Store, order ID | The original basket and hold duration, decision, deadline, and any rejection reason. |
| decision_clock | One row | Latest time used for a stock decision. A clock correction cannot revive a hold after another order takes its stock. |
| hold_lines | Store, order ID, SKU | The quantities granted to an accepted order. These stay as a record after checkout or expiry. |

Available units are the shelf count minus the quantities in live holds. A hold is live while its state is `held` and its deadline is later than the current time. Calculating availability from those rows means an expiry worker can run twice without adding stock twice.

## Reserving a basket

The till saves an order ID before its first attempt and reuses it after a timeout. The engine takes SQLite's write lock with `BEGIN IMMEDIATE`, then reads the clock. If the ID already exists, it checks the basket and duration against the original request. The same request gets the order's current state and original deadline. Changing the request under the same ID is an error.

For a new order, the engine checks every item at that store. It writes the decision and all granted lines in one transaction. A missing item or a shortage rejects the whole basket. The rejection is saved too, so a delayed retry cannot silently become a new order when more milk is available.

## Checkout and expiry

Checkout uses the same write lock. It deducts the held quantities from shelf stock and marks the order confirmed in one commit. A repeated checkout returns the recorded state. At the exact deadline, expiry wins. The worker marks due orders expired in small batches. Availability also checks the deadline directly, so a late or restarted worker never makes a customer wait for free stock.

## Operating assumptions

The engine and worker share one database on local disk with one authoritative clock. Tills send commands to that owner. A disconnected till can keep a request to retry, but needs an acknowledgement before promising the stock. SQLite serializes writers across processes. This is a reasonable trade for a small chain, with write throughput across stores as the main limit. If the write lock times out, the caller can retry the same command. Order IDs and their decisions must survive restarts for as long as retries are accepted.
