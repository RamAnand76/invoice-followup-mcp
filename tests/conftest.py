from datetime import date, timedelta

import pytest

from invoice_agent import core

TODAY = date(2026, 12, 11)


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("INVOICE_AGENT_TODAY", TODAY.isoformat())
    for var in ("INVOICE_AGENT_DISABLED", "INVOICE_AGENT_SCOPES", "INVOICE_AGENT_APPROVERS"):
        monkeypatch.delenv(var, raising=False)
    s = core.Store(tmp_path / "data")
    core.init_db(s)
    for inv_id, days_late in [("A", 10), ("B", 40), ("C", -3), ("D", 20)]:
        core.add_invoice(
            s,
            inv_id,
            f"Customer {inv_id}",
            f"{inv_id.lower()}@client.example",
            10000,
            (TODAY - timedelta(days=days_late)).isoformat(),
        )
    with core._db(s, write=True) as conn:
        conn.execute("UPDATE invoices SET status = 'paid' WHERE id = 'D'")
    return s
