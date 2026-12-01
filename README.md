# Inventory reservation engine

Two tills can see the same last carton of milk. This module gives one order the hold and tells the other till how many cartons are left. A shopper can reserve several items at once. If one item is short, the rest of the basket stays on the shelf.

The code uses Python and a single SQLite file. Each store has its own stock. The short [design note](DESIGN.md) explains the tables, the write lock and what happens when checkout meets an expiry deadline.

[Illustrated project review (PDF)](docs/project-review.pdf) · [Passing test report](docs/passing-tests.png)

## Run it locally

Use Python 3.11 or later with its standard SQLite module. The engine and tests use only the standard library. Open a terminal in the project directory. On Windows, you can use `py` in place of `python3`.

```sh
python3 -m inventory init
python3 -m inventory open-stock park milk 8
python3 -m inventory open-stock park rice 3
python3 -m inventory reserve park order-104 milk=2 rice=1 --ttl 300
python3 -m inventory stock park milk
```

At this point the store has eight cartons on hand, two held and six available. If the till missed the reply, repeat the reserve command with `order-104`. It returns the same deadline and leaves six cartons available.

```sh
python3 -m inventory confirm park order-104
python3 -m inventory stock park milk
```

After checkout the balance is six on hand, zero held and six available. You can repeat the checkout command safely. These examples create `shop.sqlite3` in the current directory. For a different file, put `--db PATH` before the command on every invocation.

## Run the expiry worker

Leave this running in a second terminal in the same directory after initializing the database.

```sh
python3 -m inventory worker --interval 1
```

The worker checks once a second and drains overdue orders in batches of 100. Stop it with Ctrl+C. It catches up after a restart. To try it, reserve one of the remaining cartons under a fresh ID with `--ttl 3`. Wait three seconds and repeat that reserve command. The receipt says `expired` and the carton is available again.

## Retry rules for the till

| What happened | What to do |
| --- | --- |
| The connection dropped before a reply arrived | Resend the original store, order ID, basket and hold duration. Save these on the till before sending the first request. |
| The order is already held, confirmed or expired | Read the returned state. A replay keeps the original deadline. Only a confirmed receipt means checkout succeeded. |
| The basket was rejected | Show the saved reason. If the shopper chooses to try again, use a fresh order ID. |
| The customer changed the basket or duration | Use a new order ID. The engine reports a conflict if an existing ID carries a different request. |
| The database was busy | Retry the same command after a short delay. The CLI uses exit code 75 for this case. |

The CLI prints receipts as JSON. An expiry or stock rejection exits with code 1. Invalid input, a conflicting ID, or an unknown checkout order exits with code 2. A successful command exits with code 0. A deadline is expressed in Unix milliseconds. The default hold is five minutes and callers can request between one second and one day.

In a shop deployment, the order service calls the Python module on the machine that owns the database. The CLI exercises those same operations locally. An offline till must wait for the inventory service to acknowledge a hold before showing it as accepted.

## Run the tests

```sh
python3 -m unittest discover -s tests -v
```

The main contention test starts 24 orders together against eight cartons. It checks for exactly eight accepted orders, 16 rejections and zero units left to reserve. Another test starts six independent till processes against the same two-item basket. The suite also covers duplicate checkouts, a lost response followed by a restart, expiry at the exact deadline and a failed write partway through a reservation. Each test creates its own temporary database.

[View the passing test report](docs/passing-tests.png)
