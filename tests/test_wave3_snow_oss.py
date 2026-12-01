"""Hermetic TDD suite for Wave 3 controls wired into Captain Snow OSS."""

import asyncio
from pathlib import Path
import pytest

from captainsnow.core.agent_loop import run_agent_loop
from captainsnow.wave3 import (
    ApprovalReplayError,
    ApprovalStore,
    CostBudgetExceeded,
    EvalCase,
    TaskTelemetry,
    Trajectory,
    run_golden_suite,
)


class _DummyRouter:
    def __init__(self, cost_usd: float = 0.01):
        self.calls = 0
        self.cost_usd = cost_usd

    async def chat(self, system, messages, tools=None, complexity="high"):
        self.calls += 1
        if self.calls == 1:
            return {
                "content": "",
                "cost_usd": self.cost_usd,
                "tool_calls": [
                    {"id": "tc1", "type": "function", "function": {"name": "echo", "arguments": '{"task":"hi"}'}}
                ],
            }
        return {"content": "DONE", "cost_usd": self.cost_usd, "tool_calls": []}


def test_snow_oss_agent_loop_telemetry_and_cost_cap(tmp_path: Path):
    async def _invoke(name, args):
        return "ok"

    tel = TaskTelemetry(max_cost_usd=0.05, audit_log_path=tmp_path / "snow_oss.jsonl")
    out = asyncio.run(run_agent_loop(_DummyRouter(0.01), _invoke, "sys", [{"role": "user", "content": "hi"}], telemetry=tel))
    assert out == "DONE"
    assert tel.summary()["span_count"] == 3

    tel_cap = TaskTelemetry(max_cost_usd=0.01)
    with pytest.raises(CostBudgetExceeded):
        asyncio.run(run_agent_loop(_DummyRouter(0.02), _invoke, "sys", [{"role": "user", "content": "hi"}], telemetry=tel_cap))


def test_snow_oss_approvals_and_evals(tmp_path: Path):
    store = ApprovalStore(tmp_path / "snow_oss_approvals.db", default_ttl_seconds=1800)
    req = store.request_approval("snow_oss_exec", {"order": 1}, actor="snow")
    store.approve(req["approval_id"], approver="chandler")
    assert store.claim_once(req["approval_id"], "snow_oss_exec", {"order": 1})["status"] == "claimed"
    with pytest.raises(ApprovalReplayError):
        store.claim_once(req["approval_id"], "snow_oss_exec", {"order": 1})

    cases = [EvalCase(case_id="snow-oss-1", prompt="Audit", expected_substrings=["PASS"], required_tools=["git"], max_steps=4, max_cost_usd=0.1, frozen=True)]
    suite = run_golden_suite(cases, runner_fn=lambda c, t: Trajectory(output_text="PASS", tools_called=["git"], steps=2, cost_usd=0.01), trials=3)
    assert suite["all_frozen_passed"] is True
    assert suite["pass_power_k"] == 1.0
