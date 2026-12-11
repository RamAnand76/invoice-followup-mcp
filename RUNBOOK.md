# Runbook: invoice follow-up agent

## What it does on its own

- Reads invoices from its own database.
- Works out which open invoices are overdue.
- Writes draft reminder emails and proposes "mark as paid" updates into an approval queue.

It never sends an email, never changes an invoice and never deletes anything.

## Where a person approves

Every email and every payment update.

```bash
python -m invoice_agent.approve list                 # what is waiting
python -m invoice_agent.approve approve 3 --by ram   # send it / apply it
python -m invoice_agent.approve reject 3 --by ram    # drop it
```

Set `INVOICE_AGENT_APPROVERS=ram,priya` to limit who can approve.

## Limits

| Limit | Default | Where |
|---|---|---|
| Reminders per invoice | 3 | `core.MAX_REMINDERS_PER_INVOICE` |
| Days between reminders | 7 | `core.MIN_DAYS_BETWEEN_REMINDERS` |
| Proposals per 24 hours | 20 | `core.MAX_ACTIONS_PER_DAY` |
| Draft length | 1,500 characters | `core.MAX_TEXT_LENGTH` |
| Tool calls per server session | 50 | `INVOICE_AGENT_MAX_TOOL_CALLS` |
| Model turns per run | 12 | `agent.run_agent(max_steps=...)` |
| Same tool call repeated | 3 times, then stop | `agent.run_agent` |
| Tool errors per run | 4, then stop | `agent.run_agent(max_tool_errors=...)` |
| Tokens per run | 60,000, then stop | `agent.run_agent(max_tokens=...)` |

After 3 reminders the agent tells you to call the customer instead.

## How to switch it off

```bash
python -m invoice_agent.approve off    # every tool refuses from now on
python -m invoice_agent.approve on     # back on
```

Or set `INVOICE_AGENT_DISABLED=1` for the server. Or set `INVOICE_AGENT_SCOPES=read` to keep it looking but not proposing.

Nothing is lost when it is off. Invoices and pending drafts stay where they are, and the team follows up by hand.

## When something looks wrong

1. Switch it off.
2. Check the audit log has not been edited: `python -m invoice_agent.approve verify-log`.
3. Read `data/audit.jsonl` for what the agent did, and `data/traces/` for what the model saw and decided.
4. Reject anything pending that looks off.
5. Add a scenario to `evals/scenarios.json` that reproduces it, fix, and rerun the evals before switching it back on.
