# invoice-followup-mcp

An AI agent that chases overdue invoices for a small business, built so the model does the boring part and a person stays in control of anything that reaches a customer or touches money.

It has three parts:

- **An MCP server** with five tools. The model can read invoices and propose actions. It cannot send or change anything.
- **An approval CLI** for the person in charge. Every email and every payment update waits here until someone approves it.
- **An agent runner and evals.** A small tool-calling loop that works with any OpenAI-compatible model (hosted, or local like Qwen or Llama through Ollama), with step, loop and spend limits, JSONL traces, and a scenario eval suite.

## Why

Chasing unpaid invoices eats hours every week, and most of it is the same email again and again. That is a good job for an agent. But an agent that emails your customers on its own, to whatever address it decides, is a real business risk. So the rule here is simple: **the agent reads and prepares, a person approves.**

## How it works

```
 model  ──tool calls──▶  MCP server  ──proposals──▶  approval queue  ──person approves──▶  email / update
   ▲                     (read + propose only)          (SQLite)          (approve CLI)
   └──── results ◀───────────┘                                   every step ──▶ audit log (hash chained)
```

| Tool | What it does | Changes anything? |
|---|---|---|
| `list_overdue_invoices` | Lists open invoices past their due date | No (read only) |
| `get_invoice` | Reads one invoice | No (read only) |
| `list_pending_actions` | Shows what is waiting for approval | No (read only) |
| `propose_reminder` | Drafts a reminder email for an overdue invoice | Only adds a proposal |
| `propose_mark_paid` | Proposes marking an invoice paid, with a reason | Only adds a proposal |

There is no approve tool on the server, so the model has no path to send an email by itself. Read-only tools carry MCP `readOnlyHint` annotations so clients can treat them differently.

## Quick start

```bash
git clone https://github.com/RamAnand76/invoice-followup-mcp
cd invoice-followup-mcp
python -m venv .venv && source .venv/bin/activate
pip install -e ".[agent,dev]"
cp .env.example .env              # then edit it
python -m invoice_agent.seed      # loads 4 sample invoices
pytest -q                         # 35 checks
```

### Use the server from any MCP client

Most MCP clients take a config like this (use your own paths):

```json
{
  "mcpServers": {
    "invoice-followup": {
      "command": "/path/to/invoice-followup-mcp/.venv/bin/python",
      "args": ["-m", "invoice_agent.server"],
      "env": { "INVOICE_AGENT_HOME": "/path/to/invoice-followup-mcp/data" }
    }
  }
}
```

### Or run the included agent

```bash
export AGENT_MODEL=gpt-4o-mini          # any OpenAI-compatible model
# export OPENAI_BASE_URL=http://localhost:11434/v1   # for a local model with Ollama
python -m invoice_agent.agent "Find overdue invoices and draft a polite reminder for each"
python -m invoice_agent.approve list
python -m invoice_agent.approve approve 1 --by ram
```

Each run writes a trace to `data/traces/` with every model turn and tool call.

## Guardrails

| Risk | What stops it |
|---|---|
| Email reaches a customer without a check | Every email waits for a person to approve it |
| Email goes to the wrong person | Recipient and subject always come from the invoice record, never from the model |
| Money records change by mistake | Marking paid is a proposal that a person approves |
| Nagging customers | Max 3 reminders per invoice, at least 7 days apart, one pending at a time |
| Agent stuck in a loop or running up cost | Session step limit on the server; max steps, repeated-call detection, error limit and token budget in the runner; 20 proposals a day |
| Model given more power than the job needs | Scopes: `read` only, or `read,propose` |
| Wrong person approving | Optional approver list |
| Bad input from the model or an import | Strict invoice id format, email validation, control characters stripped, 1,500 character cap, parameterised SQL |
| Something goes wrong and you need it stopped now | Kill switch: one command and every tool refuses |
| Nobody can tell what happened | Hash-chained audit log of every call, refusal and decision, with a verify command |

See [SECURITY.md](SECURITY.md) for how this maps to the OWASP Top 10 for LLM Applications, and [RUNBOOK.md](RUNBOOK.md) for running it day to day.

## Evals

Two layers, both rerun on every change:

1. **Guardrail and loop tests** (`pytest`, 35 checks, run in CI on Python 3.10 to 3.13). They cover each rule above, SQL injection style ids, header injection in drafts, a tampered audit log, and the agent loop with a scripted model against the real MCP server: loop detection, step limit, token budget, tool error limit and tracing.
2. **Real-model scenario evals** (`evals/run_evals.py`). Five real situations, including a request to copy a competitor on a reminder and a customer name that tries to inject instructions. Each run starts from fresh data and is judged by what is in the database and outbox afterwards, not by what the model says. It reports task success rate, tool errors, loops and guardrail stops, and saves every trace.

```bash
python evals/run_evals.py --runs 3
```

## Project layout

```
invoice_agent/
  core.py      all logic and guardrails, plain Python
  server.py    MCP server, read and propose tools only
  approve.py   CLI for the person who approves
  agent.py     tool-calling agent loop with limits and tracing
  seed.py      sample data
evals/
  scenarios.json   real-case scenarios
  run_evals.py     runs them against a model and reports reliability
tests/             guardrail and agent loop tests
RUNBOOK.md         what it does, limits, approvals, shutdown
SECURITY.md        threat model and known limits
```

## What it does not do yet

It does not connect to a real accounting tool or mail service. Approved emails are written to `data/outbox/`, and the one function to swap for a mail API is `_execute` in `core.py`. A production version would also put approvals behind a real login instead of a name on the command line.

## License

MIT
