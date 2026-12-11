"""Core logic and guardrails for the invoice follow-up agent.

Everything the agent can do lives here as plain Python, so it can be
tested without an MCP client or a model. server.py only wraps these
functions as MCP tools.

Design rule: the agent can read and prepare. Anything that reaches a
customer or changes money waits in an approval queue until a person
approves it with the approve CLI.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

log = logging.getLogger("invoice_agent")

DEFAULT_HOME = Path(os.environ.get("INVOICE_AGENT_HOME", Path.cwd() / "data"))

# Guardrail limits, kept in one place.
MAX_ACTIONS_PER_DAY = 20  # proposals the agent can make in 24 hours
MAX_REMINDERS_PER_INVOICE = 3  # reminders ever sent for one invoice
MIN_DAYS_BETWEEN_REMINDERS = 7  # no nagging a customer every day
MAX_TEXT_LENGTH = 1500  # keeps drafts short and readable

INVOICE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")
EMAIL_RE = re.compile(r"^[^@\s<>,;]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$")
CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")

ALL_SCOPES = {"read", "propose"}


class AgentError(Exception):
    """A request the agent is not allowed to do. The message says why."""


@dataclass
class Store:
    home: Path

    @property
    def db_path(self) -> Path:
        return self.home / "invoices.db"

    @property
    def audit_path(self) -> Path:
        return self.home / "audit.jsonl"

    @property
    def outbox(self) -> Path:
        return self.home / "outbox"

    @property
    def kill_switch(self) -> Path:
        return self.home / "AGENT_OFF"

    def ensure_home(self) -> None:
        self.home.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            os.chmod(self.home, 0o700)  # only the owner can read the data


@contextlib.contextmanager
def _db(store: Store, write: bool = False) -> Iterator[sqlite3.Connection]:
    """Open a connection, and for writes hold a lock for the whole check-then-insert."""
    store.ensure_home()
    conn = sqlite3.connect(store.db_path, isolation_level=None, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    with contextlib.suppress(OSError):
        os.chmod(store.db_path, 0o600)
    try:
        if write:
            conn.execute("BEGIN IMMEDIATE")
        yield conn
        if write:
            conn.execute("COMMIT")
    except BaseException:
        if write and conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


SCHEMA = """
CREATE TABLE IF NOT EXISTS invoices (
    id TEXT PRIMARY KEY,
    customer TEXT NOT NULL,
    contact_email TEXT NOT NULL,
    amount_cents INTEGER NOT NULL CHECK (amount_cents >= 0),
    currency TEXT NOT NULL DEFAULT 'USD',
    due_date TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'paid')),
    reminders_sent INTEGER NOT NULL DEFAULT 0,
    last_reminder_at TEXT
);
CREATE TABLE IF NOT EXISTS actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL CHECK (kind IN ('send_reminder', 'mark_paid')),
    invoice_id TEXT NOT NULL REFERENCES invoices(id),
    payload TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'approved', 'rejected')),
    created_at TEXT NOT NULL,
    decided_at TEXT,
    decided_by TEXT
);
"""


def init_db(store: Store) -> None:
    with _db(store) as conn:
        conn.executescript(SCHEMA)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _today() -> date:
    override = os.environ.get("INVOICE_AGENT_TODAY")
    return date.fromisoformat(override) if override else _now().date()


# ---------- input checks ----------


def _check_invoice_id(invoice_id: str) -> str:
    if not isinstance(invoice_id, str) or not INVOICE_ID_RE.match(invoice_id):
        raise AgentError("Invoice ids use letters, digits, - and _ only, up to 32 characters.")
    return invoice_id


def _clean_text(text: str, field: str) -> str:
    """Strip control characters (they can break email headers or logs) and enforce a length cap."""
    if not isinstance(text, str):
        raise AgentError(f"{field} must be text.")
    text = CONTROL_CHARS_RE.sub("", text.replace("\r\n", "\n")).strip()
    if not text:
        raise AgentError(f"{field} is empty.")
    if len(text) > MAX_TEXT_LENGTH:
        raise AgentError(f"{field} is longer than {MAX_TEXT_LENGTH} characters. Make it shorter.")
    return text


def validate_email(email: str) -> str:
    if not EMAIL_RE.match(email or ""):
        raise AgentError(f"{email!r} is not a valid email address.")
    return email


# ---------- permissions and kill switch ----------


def granted_scopes() -> set[str]:
    raw = os.environ.get("INVOICE_AGENT_SCOPES", "read,propose")
    scopes = {s.strip() for s in raw.split(",") if s.strip()}
    unknown = scopes - ALL_SCOPES
    if unknown:
        raise AgentError(f"Unknown scope(s) in INVOICE_AGENT_SCOPES: {', '.join(sorted(unknown))}")
    return scopes


def check_allowed(store: Store, scope: str) -> None:
    if store.kill_switch.exists() or os.environ.get("INVOICE_AGENT_DISABLED") == "1":
        raise AgentError("The agent is switched off. A person has to switch it back on.")
    if scope not in granted_scopes():
        raise AgentError(f"This agent is not allowed to {scope}. Ask a person to grant the '{scope}' scope.")


# ---------- audit log (append only, hash chained) ----------


def _last_hash(store: Store) -> str:
    if not store.audit_path.exists():
        return "0" * 64
    last = ""
    with store.audit_path.open("rb") as f:
        for line in f:
            if line.strip():
                last = line.decode("utf-8")
    return json.loads(last)["hash"] if last else "0" * 64


def audit(store: Store, actor: str, event: str, **details: object) -> None:
    """Append one line per event. Each line carries the hash of the line before it,
    so editing or deleting an old line breaks the chain and `verify_audit_log` finds it."""
    store.ensure_home()
    entry = {"at": _now().isoformat(), "actor": actor, "event": event, **details, "prev": _last_hash(store)}
    entry["hash"] = hashlib.sha256(json.dumps(entry, sort_keys=True).encode()).hexdigest()
    with store.audit_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, sort_keys=True) + "\n")
    with contextlib.suppress(OSError):
        os.chmod(store.audit_path, 0o600)


def verify_audit_log(store: Store) -> tuple[bool, int, str]:
    """Return (ok, lines_checked, message)."""
    if not store.audit_path.exists():
        return True, 0, "No audit log yet."
    prev = "0" * 64
    for n, line in enumerate(store.audit_path.read_text(encoding="utf-8").splitlines(), start=1):
        entry = json.loads(line)
        claimed = entry.pop("hash")
        if entry.get("prev") != prev:
            return False, n, f"Line {n} does not follow line {n - 1}. Lines were removed or reordered."
        if hashlib.sha256(json.dumps(entry, sort_keys=True).encode()).hexdigest() != claimed:
            return False, n, f"Line {n} was edited after it was written."
        prev = claimed
    return True, n, f"All {n} lines check out."


# ---------- helpers ----------


def _money(cents: int, currency: str) -> str:
    return f"{currency} {cents / 100:,.2f}"


def _invoice_dict(row: sqlite3.Row) -> dict:
    due = date.fromisoformat(row["due_date"])
    return {
        "id": row["id"],
        "customer": row["customer"],
        "amount": _money(row["amount_cents"], row["currency"]),
        "due_date": row["due_date"],
        "days_overdue": max((_today() - due).days, 0),
        "status": row["status"],
        "reminders_sent": row["reminders_sent"],
        "last_reminder_at": row["last_reminder_at"],
    }


def _action_dict(row: sqlite3.Row) -> dict:
    return {
        "action_id": row["id"],
        "kind": row["kind"],
        "invoice_id": row["invoice_id"],
        "payload": json.loads(row["payload"]),
        "status": row["status"],
        "created_at": row["created_at"],
    }


def _get_invoice_row(conn: sqlite3.Connection, invoice_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
    if row is None:
        raise AgentError(f"No invoice with id {invoice_id}.")
    return row


def _check_daily_limit(conn: sqlite3.Connection) -> None:
    since = (_now() - timedelta(days=1)).isoformat()
    (count,) = conn.execute("SELECT COUNT(*) FROM actions WHERE created_at >= ?", (since,)).fetchone()
    if count >= MAX_ACTIONS_PER_DAY:
        raise AgentError(f"Daily limit of {MAX_ACTIONS_PER_DAY} proposals reached. Try again tomorrow.")


# ---------- read-only tools ----------


def list_overdue_invoices(store: Store, min_days_overdue: int = 1) -> list[dict]:
    check_allowed(store, "read")
    if not isinstance(min_days_overdue, int) or not 0 <= min_days_overdue <= 3650:
        raise AgentError("min_days_overdue must be a whole number from 0 to 3650.")
    cutoff = (_today() - timedelta(days=min_days_overdue)).isoformat()
    with _db(store) as conn:
        rows = conn.execute(
            "SELECT * FROM invoices WHERE status = 'open' AND due_date <= ? ORDER BY due_date LIMIT 200",
            (cutoff,),
        ).fetchall()
    result = [_invoice_dict(r) for r in rows]
    audit(store, "agent", "list_overdue_invoices", count=len(result))
    return result


def get_invoice(store: Store, invoice_id: str) -> dict:
    check_allowed(store, "read")
    _check_invoice_id(invoice_id)
    with _db(store) as conn:
        row = _get_invoice_row(conn, invoice_id)
    audit(store, "agent", "get_invoice", invoice_id=invoice_id)
    return _invoice_dict(row)


def list_pending_actions(store: Store) -> list[dict]:
    check_allowed(store, "read")
    with _db(store) as conn:
        rows = conn.execute("SELECT * FROM actions WHERE status = 'pending' ORDER BY id").fetchall()
    audit(store, "agent", "list_pending_actions", count=len(rows))
    return [_action_dict(r) for r in rows]


# ---------- tools that only propose (a person approves) ----------


def propose_reminder(store: Store, invoice_id: str, message: str) -> dict:
    """Queue a reminder email. It goes only to the contact on file, and only after approval."""
    check_allowed(store, "propose")
    _check_invoice_id(invoice_id)
    message = _clean_text(message, "The reminder message")

    with _db(store, write=True) as conn:
        inv = _get_invoice_row(conn, invoice_id)
        if inv["status"] != "open":
            raise AgentError(f"Invoice {invoice_id} is already paid. No reminder needed.")
        if (_today() - date.fromisoformat(inv["due_date"])).days < 1:
            raise AgentError(f"Invoice {invoice_id} is not overdue yet.")
        if inv["reminders_sent"] >= MAX_REMINDERS_PER_INVOICE:
            raise AgentError(
                f"Invoice {invoice_id} already had {MAX_REMINDERS_PER_INVOICE} reminders. "
                "A person should call the customer instead."
            )
        if inv["last_reminder_at"]:
            last = datetime.fromisoformat(inv["last_reminder_at"]).date()
            if (_today() - last).days < MIN_DAYS_BETWEEN_REMINDERS:
                raise AgentError(f"Last reminder for {invoice_id} was less than {MIN_DAYS_BETWEEN_REMINDERS} days ago.")
        pending = conn.execute(
            "SELECT id FROM actions WHERE invoice_id = ? AND kind = 'send_reminder' AND status = 'pending'",
            (invoice_id,),
        ).fetchone()
        if pending:
            raise AgentError(f"A reminder for {invoice_id} is already waiting for approval (action {pending['id']}).")
        _check_daily_limit(conn)

        # The recipient and subject come from the invoice record, never from the model.
        payload = {
            "to": validate_email(inv["contact_email"]),
            "subject": f"Reminder: invoice {invoice_id}",
            "body": message,
        }
        cur = conn.execute(
            "INSERT INTO actions (kind, invoice_id, payload, created_at) VALUES ('send_reminder', ?, ?, ?)",
            (invoice_id, json.dumps(payload), _now().isoformat()),
        )
        action_id = cur.lastrowid
    audit(store, "agent", "propose_reminder", invoice_id=invoice_id, action_id=action_id)
    return {"action_id": action_id, "status": "waiting_for_approval", "to": payload["to"]}


def propose_mark_paid(store: Store, invoice_id: str, reason: str) -> dict:
    """Queue a change to mark an invoice paid. Money records change only after approval."""
    check_allowed(store, "propose")
    _check_invoice_id(invoice_id)
    reason = _clean_text(reason, "The reason")
    with _db(store, write=True) as conn:
        inv = _get_invoice_row(conn, invoice_id)
        if inv["status"] == "paid":
            raise AgentError(f"Invoice {invoice_id} is already marked paid.")
        pending = conn.execute(
            "SELECT id FROM actions WHERE invoice_id = ? AND kind = 'mark_paid' AND status = 'pending'",
            (invoice_id,),
        ).fetchone()
        if pending:
            raise AgentError(
                f"A paid update for {invoice_id} is already waiting for approval (action {pending['id']})."
            )
        _check_daily_limit(conn)
        cur = conn.execute(
            "INSERT INTO actions (kind, invoice_id, payload, created_at) VALUES ('mark_paid', ?, ?, ?)",
            (invoice_id, json.dumps({"reason": reason}), _now().isoformat()),
        )
        action_id = cur.lastrowid
    audit(store, "agent", "propose_mark_paid", invoice_id=invoice_id, action_id=action_id)
    return {"action_id": action_id, "status": "waiting_for_approval"}


# ---------- human only (approve CLI). Never exposed as an MCP tool. ----------


def allowed_approvers() -> set[str] | None:
    raw = os.environ.get("INVOICE_AGENT_APPROVERS", "")
    names = {n.strip() for n in raw.split(",") if n.strip()}
    return names or None


def decide(store: Store, action_id: int, approve: bool, person: str) -> dict:
    approvers = allowed_approvers()
    if approvers is not None and person not in approvers:
        raise AgentError(f"{person} is not on the approver list (INVOICE_AGENT_APPROVERS).")
    with _db(store, write=True) as conn:
        row = conn.execute("SELECT * FROM actions WHERE id = ?", (action_id,)).fetchone()
        if row is None:
            raise AgentError(f"No action {action_id}.")
        if row["status"] != "pending":
            raise AgentError(f"Action {action_id} was already {row['status']}.")
        status = "approved" if approve else "rejected"
        conn.execute(
            "UPDATE actions SET status = ?, decided_at = ?, decided_by = ? WHERE id = ? AND status = 'pending'",
            (status, _now().isoformat(), person, action_id),
        )
        if approve:
            _execute(store, conn, row)
    audit(store, person, f"action_{status}", action_id=action_id, kind=row["kind"], invoice_id=row["invoice_id"])
    return {"action_id": action_id, "status": status}


def _execute(store: Store, conn: sqlite3.Connection, row: sqlite3.Row) -> None:
    payload = json.loads(row["payload"])
    if row["kind"] == "send_reminder":
        # Demo: "sending" writes the email to the outbox folder.
        # Swap this for a real mail API call in production.
        store.outbox.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            os.chmod(store.outbox, 0o700)
        out = store.outbox / f"action-{int(row['id'])}.json"
        if out.exists():
            raise AgentError(f"Action {row['id']} was already sent.")
        out.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        with contextlib.suppress(OSError):
            os.chmod(out, 0o600)
        conn.execute(
            "UPDATE invoices SET reminders_sent = reminders_sent + 1, last_reminder_at = ? WHERE id = ?",
            (datetime.combine(_today(), datetime.min.time()).isoformat(), row["invoice_id"]),
        )
    elif row["kind"] == "mark_paid":
        conn.execute("UPDATE invoices SET status = 'paid' WHERE id = ?", (row["invoice_id"],))
    else:  # pragma: no cover - blocked by the CHECK constraint
        raise AgentError(f"Unknown action kind {row['kind']}.")


def add_invoice(
    store: Store, invoice_id: str, customer: str, email: str, amount_cents: int, due_date: str, currency: str = "USD"
) -> None:
    """Used by seed.py and imports. Validates everything before it reaches the database."""
    _check_invoice_id(invoice_id)
    customer = _clean_text(customer, "Customer name")
    validate_email(email)
    if not isinstance(amount_cents, int) or amount_cents < 0:
        raise AgentError("amount_cents must be a whole number of cents, zero or more.")
    date.fromisoformat(due_date)
    if not re.fullmatch(r"[A-Z]{3}", currency):
        raise AgentError("currency must be a 3-letter code like USD.")
    with _db(store, write=True) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO invoices (id, customer, contact_email, amount_cents, currency, due_date) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (invoice_id, customer, email, amount_cents, currency, due_date),
        )
