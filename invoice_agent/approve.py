"""Command line for the person who approves the agent's proposals.

python -m invoice_agent.approve list
python -m invoice_agent.approve approve 3 --by ram
python -m invoice_agent.approve reject 3 --by ram
python -m invoice_agent.approve off           # kill switch
python -m invoice_agent.approve on
python -m invoice_agent.approve verify-log    # check nobody edited the audit log
"""

from __future__ import annotations

import argparse
import json
import sys

from . import core


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="approve")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    for name in ("approve", "reject"):
        s = sub.add_parser(name)
        s.add_argument("action_id", type=int)
        s.add_argument("--by", required=True, help="who is deciding")
    sub.add_parser("off")
    sub.add_parser("on")
    sub.add_parser("verify-log")
    args = p.parse_args(argv)

    store = core.Store(core.DEFAULT_HOME)
    core.init_db(store)

    try:
        if args.cmd == "list":
            with core._db(store) as conn:
                rows = conn.execute("SELECT * FROM actions WHERE status = 'pending' ORDER BY id").fetchall()
            if not rows:
                print("Nothing waiting for approval.")
            for r in rows:
                print(f"[{r['id']}] {r['kind']} for {r['invoice_id']}")
                print(json.dumps(json.loads(r["payload"]), indent=2))
        elif args.cmd in ("approve", "reject"):
            print(core.decide(store, args.action_id, args.cmd == "approve", args.by))
        elif args.cmd == "off":
            store.ensure_home()
            store.kill_switch.touch()
            core.audit(store, "human", "agent_switched_off")
            print("Agent switched off. Every tool will refuse until you run `on`.")
        elif args.cmd == "on":
            store.kill_switch.unlink(missing_ok=True)
            core.audit(store, "human", "agent_switched_on")
            print("Agent switched on.")
        elif args.cmd == "verify-log":
            ok, _, message = core.verify_audit_log(store)
            print(message)
            return 0 if ok else 1
    except core.AgentError as e:
        print(f"Refused: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
