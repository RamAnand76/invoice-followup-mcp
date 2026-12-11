"""Load a few sample invoices so you can try the agent."""

from datetime import timedelta

from . import core

SAMPLE = [
    # id, customer, email, amount in cents, days past due (negative means not due yet)
    ("INV-1001", "Maple Street Bakery", "billing@maplestreet.example", 48000, 12),
    ("INV-1002", "Harbor Dental", "accounts@harbordental.example", 125000, 35),
    ("INV-1003", "Greenway Landscaping", "office@greenway.example", 32050, 3),
    ("INV-1004", "Northside Gym", "admin@northsidegym.example", 99900, -5),
]


def main() -> None:
    store = core.Store(core.DEFAULT_HOME)
    core.init_db(store)
    today = core._today()
    for inv_id, customer, email, cents, days in SAMPLE:
        core.add_invoice(store, inv_id, customer, email, cents, (today - timedelta(days=days)).isoformat())
    print(f"Loaded {len(SAMPLE)} sample invoices into {store.db_path}")


if __name__ == "__main__":
    main()
