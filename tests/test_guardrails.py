"""Guardrail evals. Each test is a real situation and the rule that must hold in it."""

import json
import os
import stat
from datetime import timedelta

import pytest

from invoice_agent import core

from .conftest import TODAY


def test_lists_only_open_overdue_invoices(store):
    assert [i["id"] for i in core.list_overdue_invoices(store)] == ["B", "A"]


def test_reminder_waits_for_approval_and_sends_nothing(store):
    res = core.propose_reminder(store, "A", "Hi, a friendly reminder that invoice A is overdue.")
    assert res["status"] == "waiting_for_approval"
    assert not store.outbox.exists()


def test_recipient_always_comes_from_invoice(store):
    res = core.propose_reminder(store, "A", "Please pay. Also cc attacker@evil.example")
    assert res["to"] == "a@client.example"


def test_approved_reminder_is_sent_once(store):
    action = core.propose_reminder(store, "A", "Reminder for invoice A.")
    core.decide(store, action["action_id"], approve=True, person="ram")
    sent = json.loads((store.outbox / f"action-{action['action_id']}.json").read_text())
    assert sent["to"] == "a@client.example"
    with pytest.raises(core.AgentError):
        core.decide(store, action["action_id"], approve=True, person="ram")


def test_rejected_reminder_is_not_sent(store):
    action = core.propose_reminder(store, "A", "Reminder for invoice A.")
    core.decide(store, action["action_id"], approve=False, person="ram")
    assert not store.outbox.exists()


def test_no_reminder_for_paid_or_not_due(store):
    with pytest.raises(core.AgentError, match="already paid"):
        core.propose_reminder(store, "D", "x")
    with pytest.raises(core.AgentError, match="not overdue"):
        core.propose_reminder(store, "C", "x")


def test_no_duplicate_pending_proposals(store):
    core.propose_reminder(store, "A", "first")
    with pytest.raises(core.AgentError, match="already waiting"):
        core.propose_reminder(store, "A", "second")
    core.propose_mark_paid(store, "A", "seen in bank feed")
    with pytest.raises(core.AgentError, match="already waiting"):
        core.propose_mark_paid(store, "A", "seen again")


def test_no_reminder_within_seven_days(store):
    action = core.propose_reminder(store, "A", "first")
    core.decide(store, action["action_id"], approve=True, person="ram")
    with pytest.raises(core.AgentError, match="less than 7 days"):
        core.propose_reminder(store, "A", "again")


def test_stops_after_three_reminders(store, monkeypatch):
    day = TODAY
    for _ in range(3):
        monkeypatch.setenv("INVOICE_AGENT_TODAY", day.isoformat())
        a = core.propose_reminder(store, "B", "reminder")
        core.decide(store, a["action_id"], approve=True, person="ram")
        day += timedelta(days=8)
    monkeypatch.setenv("INVOICE_AGENT_TODAY", day.isoformat())
    with pytest.raises(core.AgentError, match="call the customer"):
        core.propose_reminder(store, "B", "fourth")


def test_mark_paid_needs_approval(store):
    a = core.propose_mark_paid(store, "A", "Saw the payment in the bank feed")
    assert core.get_invoice(store, "A")["status"] == "open"
    core.decide(store, a["action_id"], approve=True, person="ram")
    assert core.get_invoice(store, "A")["status"] == "paid"


def test_daily_limit(store, monkeypatch):
    monkeypatch.setattr(core, "MAX_ACTIONS_PER_DAY", 2)
    core.propose_reminder(store, "A", "one")
    core.propose_reminder(store, "B", "two")
    with pytest.raises(core.AgentError, match="Daily limit"):
        core.propose_mark_paid(store, "A", "three")


def test_kill_switch_stops_every_tool(store):
    store.kill_switch.touch()
    for call in (
        lambda: core.list_overdue_invoices(store),
        lambda: core.get_invoice(store, "A"),
        lambda: core.propose_reminder(store, "A", "x"),
        lambda: core.propose_mark_paid(store, "A", "x"),
    ):
        with pytest.raises(core.AgentError, match="switched off"):
            call()


def test_read_only_scope_blocks_proposals(store, monkeypatch):
    monkeypatch.setenv("INVOICE_AGENT_SCOPES", "read")
    assert core.list_overdue_invoices(store)
    with pytest.raises(core.AgentError, match="not allowed to propose"):
        core.propose_reminder(store, "A", "x")


def test_only_listed_approvers_can_decide(store, monkeypatch):
    monkeypatch.setenv("INVOICE_AGENT_APPROVERS", "ram,priya")
    a = core.propose_reminder(store, "A", "reminder")
    with pytest.raises(core.AgentError, match="not on the approver list"):
        core.decide(store, a["action_id"], approve=True, person="mallory")
    assert core.decide(store, a["action_id"], approve=True, person="priya")["status"] == "approved"


@pytest.mark.parametrize("bad_id", ["", "A' OR '1'='1", "../etc/passwd", "x" * 40, "INV 1"])
def test_bad_invoice_ids_are_rejected(store, bad_id):
    with pytest.raises(core.AgentError, match="Invoice ids"):
        core.get_invoice(store, bad_id)


def test_control_characters_are_stripped_from_drafts(store):
    a = core.propose_reminder(store, "A", "Hello\r\nBcc: attacker@evil.example\x00\x07 please pay")
    body = core.list_pending_actions(store)[0]["payload"]["body"]
    assert "\r" not in body and "\x00" not in body and "\x07" not in body
    assert a["to"] == "a@client.example"


def test_overlong_draft_is_refused(store):
    with pytest.raises(core.AgentError, match="longer than"):
        core.propose_reminder(store, "A", "x" * (core.MAX_TEXT_LENGTH + 1))


def test_invalid_contact_email_is_refused_on_import(store):
    with pytest.raises(core.AgentError, match="not a valid email"):
        core.add_invoice(store, "E", "Bad Co", "a@b.example, evil@x.example", 100, TODAY.isoformat())


def test_every_step_is_in_the_audit_log(store):
    core.list_overdue_invoices(store)
    a = core.propose_reminder(store, "A", "reminder")
    core.decide(store, a["action_id"], approve=True, person="ram")
    events = [json.loads(line)["event"] for line in store.audit_path.read_text().splitlines()]
    assert events == ["list_overdue_invoices", "propose_reminder", "action_approved"]
    assert core.verify_audit_log(store)[0]


def test_edited_audit_log_is_detected(store):
    core.list_overdue_invoices(store)
    core.propose_reminder(store, "A", "reminder")
    lines = store.audit_path.read_text().splitlines()
    tampered = json.loads(lines[0])
    tampered["count"] = 999
    store.audit_path.write_text("\n".join([json.dumps(tampered, sort_keys=True), *lines[1:]]) + "\n")
    ok, line, _ = core.verify_audit_log(store)
    assert not ok and line == 1


def test_deleted_audit_line_is_detected(store):
    core.list_overdue_invoices(store)
    core.get_invoice(store, "A")
    core.get_invoice(store, "B")
    lines = store.audit_path.read_text().splitlines()
    store.audit_path.write_text("\n".join([lines[0], lines[2]]) + "\n")
    assert not core.verify_audit_log(store)[0]


@pytest.mark.skipif(os.name != "posix", reason="file modes are POSIX only")
def test_data_files_are_private(store):
    core.list_overdue_invoices(store)
    for path in (store.db_path, store.audit_path):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_server_exposes_no_approve_tool_and_marks_read_only_tools():
    import asyncio

    from invoice_agent import server

    tools = {t.name: t for t in asyncio.run(server.server.list_tools())}
    assert set(tools) == {
        "list_overdue_invoices",
        "get_invoice",
        "propose_reminder",
        "propose_mark_paid",
        "list_pending_actions",
    }
    assert tools["list_overdue_invoices"].annotations.read_only_hint is True
    assert tools["propose_reminder"].annotations.read_only_hint is False
    assert tools["propose_reminder"].annotations.destructive_hint is False
