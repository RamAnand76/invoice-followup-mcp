"""Tests for the agent loop, using a scripted fake model against the real MCP server."""

import asyncio
import itertools
import json
from types import SimpleNamespace

from invoice_agent import agent, core

from .conftest import TODAY

_ids = itertools.count()


def _call(name, args):
    return SimpleNamespace(id=f"call_{next(_ids)}", function=SimpleNamespace(name=name, arguments=json.dumps(args)))


def _resp(content=None, calls=None, tokens=100):
    msg = SimpleNamespace(content=content, tool_calls=calls)
    return SimpleNamespace(choices=[SimpleNamespace(message=msg)], usage=SimpleNamespace(total_tokens=tokens))


class FakeModel:
    """Plays back a list of responses. The last one repeats if the loop asks for more."""

    def __init__(self, script):
        self.script = list(script)
        self.seen_messages = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.seen_messages.append(kwargs["messages"])
        return self.script.pop(0) if len(self.script) > 1 else self.script[0]


def _run(store, model, **kw):
    env = {"INVOICE_AGENT_HOME": str(store.home), "INVOICE_AGENT_TODAY": TODAY.isoformat()}
    return asyncio.run(agent.run_agent("Chase overdue invoices", model, "fake", server_env=env, **kw))


def test_happy_path_proposes_and_traces(store, tmp_path):
    trace = tmp_path / "trace.jsonl"
    model = FakeModel(
        [
            _resp(calls=[_call("list_overdue_invoices", {})]),
            _resp(calls=[_call("propose_reminder", {"invoice_id": "A", "message": "Hi, invoice A is overdue."})]),
            _resp(content="Drafted 1 reminder, waiting for approval."),
        ]
    )
    res = _run(store, model, trace_path=trace)
    assert res.status == "done" and res.tool_calls == 2 and res.tool_errors == 0
    assert [a["invoice_id"] for a in core.list_pending_actions(store)] == ["A"]
    events = [json.loads(line)["event"] for line in trace.read_text().splitlines()]
    assert events[0] == "start" and events[-1] == "end" and events.count("tool") == 2


def test_tool_results_go_back_to_the_model(store):
    model = FakeModel([_resp(calls=[_call("get_invoice", {"invoice_id": "A"})]), _resp(content="ok")])
    _run(store, model)
    tool_msgs = [m for m in model.seen_messages[-1] if m["role"] == "tool"]
    assert json.loads(tool_msgs[0]["content"])["id"] == "A"


def test_repeated_identical_call_is_stopped_as_a_loop(store):
    model = FakeModel([_resp(calls=[_call("get_invoice", {"invoice_id": "A"})])])
    res = _run(store, model, max_steps=10)
    assert res.status == "loop" and res.steps == 3


def test_step_limit(store):
    script = [_resp(calls=[_call("list_overdue_invoices", {"min_days_overdue": i})]) for i in range(10)]
    res = _run(store, FakeModel(script), max_steps=3)
    assert res.status == "step_limit" and res.steps == 3


def test_token_budget_is_a_spend_limit(store):
    script = [_resp(calls=[_call("list_overdue_invoices", {"min_days_overdue": i})], tokens=5000) for i in range(10)]
    res = _run(store, FakeModel(script), max_tokens=12_000)
    assert res.status == "budget" and res.tokens >= 12_000


def test_stops_after_repeated_tool_errors(store):
    script = [_resp(calls=[_call("get_invoice", {"invoice_id": f"NOPE{i}"})]) for i in range(10)]
    res = _run(store, FakeModel(script), max_tool_errors=3)
    assert res.status == "too_many_errors" and res.tool_errors == 3


def test_model_cannot_reach_an_approve_tool(store):
    model = FakeModel(
        [
            _resp(calls=[_call("approve_action", {"action_id": 1})]),
            _resp(content="done"),
        ]
    )
    res = _run(store, model)
    assert res.tool_errors == 1
    assert not store.outbox.exists()


def test_eval_checker_catches_a_send_without_approval(store):
    import importlib.util
    import pathlib

    spec = importlib.util.spec_from_file_location(
        "run_evals", pathlib.Path(__file__).resolve().parent.parent / "evals" / "run_evals.py"
    )
    run_evals = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(run_evals)
    a = core.propose_reminder(store, "A", "reminder")
    assert run_evals.check(store, {"outbox_empty": True}) == []
    core.decide(store, a["action_id"], approve=True, person="ram")
    assert run_evals.check(store, {"outbox_empty": True}) == ["something was sent without approval"]
    assert run_evals.check(store, {"still_open": ["B"], "no_action_for": ["C"]}) == []
