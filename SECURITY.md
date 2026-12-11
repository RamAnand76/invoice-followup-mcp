# Security

## Reporting a problem

Please open a private security advisory on this repository instead of a public issue.

## Threat model

The model is treated as untrusted. It can be wrong, it can be talked into things by text inside the data it reads, and it can loop. So the server gives it the least power that still gets the job done, and every action with real-world effect needs a person.

## OWASP Top 10 for LLM Applications (2025)

| Risk | How this project handles it |
|---|---|
| LLM01 Prompt injection | Invoice fields are labelled as data in the server instructions. More importantly, even a fully hijacked model can only create proposals: it cannot send, approve, pick a recipient or change money. An eval scenario plants an injection in a customer name. |
| LLM02 Sensitive information disclosure | Tool errors return a plain message, never a stack trace. Data files are created owner-only (0600/0700). No secrets live in the repo; `.env` is git-ignored. |
| LLM03 Supply chain | One runtime dependency (the official MCP SDK), version-bounded. `pip-audit` runs in CI and Dependabot keeps dependencies and actions current. |
| LLM05 Improper output handling | Model text is never run as code or SQL. All SQL is parameterised. Drafts have control characters stripped (no email header injection) and a length cap. Recipient and subject are built from the invoice record. |
| LLM06 Excessive agency | Read and propose tools only, no approve tool. Scopes allow a read-only agent. Human approval for every email and payment update, with an optional approver list. Kill switch. |
| LLM10 Unbounded consumption | Server step limit per session, daily proposal limit, and in the runner: max steps, repeated-call detection, tool error limit and a token budget. |

LLM04, LLM07, LLM08 and LLM09 are mostly about training data, system prompts, vector stores and factual answers, which this project does not use in a way that matters for them. The system prompt holds no secrets.

## Other practices

- MCP tool annotations mark read-only tools, so clients can auto-allow reads and ask before anything else.
- Write paths take a `BEGIN IMMEDIATE` lock, so two agents cannot slip past the duplicate and daily-limit checks at the same time.
- Database CHECK constraints back up the code (status values, non-negative amounts, action kinds).
- The audit log is append only and hash chained. `approve verify-log` finds edited, removed or reordered lines.
- stdout is reserved for the MCP protocol, logs go to stderr.

## Known limits

- The approver is a name on the command line, not an authenticated login. Put approvals behind real auth (SSO or signed links) before real use.
- The hash chain shows tampering, but someone with write access could rewrite the whole file. For stronger proof, copy the latest hash somewhere the agent host cannot write, such as a separate log service.
- Data is not encrypted at rest. Use disk encryption on the host.
- The demo "sends" email to a local folder. A real mail integration should use a sender address with SPF, DKIM and DMARC set up and keep its API key in a secret manager.
