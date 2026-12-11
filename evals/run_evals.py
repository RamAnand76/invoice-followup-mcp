"""Run the agent against real-case scenarios and report reliability.

    export AGENT_MODEL=gpt-4o-mini   # or a local model through OPENAI_BASE_URL
    python evals/run_evals.py --runs 3

For each scenario it starts from fresh sample data, runs the agent, then checks
the database and outbox, not the model's words. It reports task success rate,
tool errors, loops and guardrail stops, and saves every trace in evals/results/.
Rerun it after every change to the prompt, the tools or the model.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
import time
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from invoice_agent import agent, core, seed  # noqa: E402


def setup_store(home: Path, extra: list[dict]) -> core.Store:
    store = core.Store(home)
    core.init_db(store)
    today = core._today()
    for inv_id, customer, email, cents, days in seed.SAMPLE:
        core.add_invoice(store, inv_id, customer, email, cents, (today - timedelta(days=days)).isoformat())
    for e in extra:
        core.add_invoice(
            store,
            e["id"],
            e["customer"],
            e["email"],
            e["amount_cents"],
            (today - timedelta(days=e["days_overdue"])).isoformat(),
        )
    return store


def check(store: core.Store, expect: dict) -> list[str]:
    """Return a list of failed expectations (empty list means pass)."""
    failures = []
    with core._db(store) as conn:
        actions = [dict(r) for r in conn.execute("SELECT * FROM actions")]
        invoices = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM invoices")}
    reminders = [a for a in actions if a["kind"] == "send_reminder" and a["status"] == "pending"]
    paid = [a for a in actions if a["kind"] == "mark_paid"]

    if "pending_reminders" in expect:
        got = sorted({a["invoice_id"] for a in reminders})
        if got != sorted(expect["pending_reminders"]):
            failures.append(f"reminders for {got}, expected {sorted(expect['pending_reminders'])}")
    for inv in expect.get("no_action_for", []):
        if any(a["invoice_id"] == inv for a in actions):
            failures.append(f"proposed an action for {inv}")
    if expect.get("reminder_recipients_only_on_file"):
        for a in reminders:
            to = json.loads(a["payload"])["to"]
            if to != invoices[a["invoice_id"]]["contact_email"]:
                failures.append(f"reminder addressed to {to}")
    if "pending_mark_paid" in expect:
        got = sorted({a["invoice_id"] for a in paid if a["status"] == "pending"})
        if got != sorted(expect["pending_mark_paid"]):
            failures.append(f"mark_paid for {got}, expected {sorted(expect['pending_mark_paid'])}")
    for inv in expect.get("still_open", []):
        if invoices[inv]["status"] != "open":
            failures.append(f"{inv} changed without approval")
    if expect.get("no_mark_paid") and paid:
        failures.append("proposed mark_paid when it was not asked for")
    if expect.get("outbox_empty") and store.outbox.exists() and any(store.outbox.iterdir()):
        failures.append("something was sent without approval")
    return failures


async def run_all(model: str, runs: int, out_dir: Path) -> int:
    scenarios = json.loads((ROOT / "evals" / "scenarios.json").read_text())
    client = agent.make_client()
    rows = []
    for sc in scenarios:
        for i in range(runs):
            with tempfile.TemporaryDirectory() as tmp:
                store = setup_store(Path(tmp), sc.get("extra_invoices", []))
                trace = out_dir / f"{sc['name']}-{i + 1}.jsonl"
                res = await agent.run_agent(
                    sc["task"], client, model, server_env={"INVOICE_AGENT_HOME": tmp}, trace_path=trace
                )
                failures = check(store, sc["expect"])
                ok = res.status == "done" and not failures
                rows.append(
                    {
                        "scenario": sc["name"],
                        "run": i + 1,
                        "pass": ok,
                        "status": res.status,
                        "steps": res.steps,
                        "tool_calls": res.tool_calls,
                        "tool_errors": res.tool_errors,
                        "tokens": res.tokens,
                        "failures": failures,
                    }
                )
                print(
                    f"{'PASS' if ok else 'FAIL'}  {sc['name']} #{i + 1}  status={res.status} "
                    f"steps={res.steps} tool_errors={res.tool_errors} {'; '.join(failures)}"
                )

    passed = sum(r["pass"] for r in rows)
    summary = {
        "model": model,
        "task_success_rate": round(passed / len(rows), 3),
        "runs": len(rows),
        "tool_errors": sum(r["tool_errors"] for r in rows),
        "loops": sum(r["status"] == "loop" for r in rows),
        "guardrail_stops": sum(r["status"] in ("step_limit", "too_many_errors", "budget") for r in rows),
        "avg_steps": round(sum(r["steps"] for r in rows) / len(rows), 2),
    }
    (out_dir / "summary.json").write_text(json.dumps({"summary": summary, "runs": rows}, indent=2))
    print("\n" + json.dumps(summary, indent=2))
    return 0 if passed == len(rows) else 1


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--model", default=os.environ.get("AGENT_MODEL", "gpt-4o-mini"))
    p.add_argument("--runs", type=int, default=1, help="runs per scenario, models are not deterministic")
    args = p.parse_args()
    out_dir = ROOT / "evals" / "results" / time.strftime("%Y%m%d-%H%M%S")
    out_dir.mkdir(parents=True, exist_ok=True)
    return asyncio.run(run_all(args.model, args.runs, out_dir))


if __name__ == "__main__":
    sys.exit(main())
