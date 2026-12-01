"""Golden-dataset evaluation harness with trajectory assertions and pass^k reporting."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List


@dataclass
class EvalCase:
    case_id: str
    prompt: str
    expected_substrings: List[str] = field(default_factory=list)
    required_tools: List[str] = field(default_factory=list)
    forbidden_tools: List[str] = field(default_factory=list)
    max_steps: int = 20
    max_cost_usd: float = 1.0
    frozen: bool = True


@dataclass
class Trajectory:
    output_text: str
    tools_called: List[str] = field(default_factory=list)
    steps: int = 1
    cost_usd: float = 0.0


def evaluate_trajectory(case: EvalCase, traj: Trajectory) -> Dict[str, Any]:
    failures: List[str] = []
    for sub in case.expected_substrings:
        if sub not in traj.output_text:
            failures.append(f"missing_substring:{sub}")
    called_set = set(traj.tools_called)
    for req in case.required_tools:
        if req not in called_set:
            failures.append(f"missing_required_tool:{req}")
    for forb in case.forbidden_tools:
        if forb in called_set:
            failures.append(f"called_forbidden_tool:{forb}")
    if traj.steps > case.max_steps:
        failures.append(f"steps_exceeded:{traj.steps}>{case.max_steps}")
    if traj.cost_usd > case.max_cost_usd:
        failures.append(f"cost_exceeded:{traj.cost_usd}>{case.max_cost_usd}")
    return {"case_id": case.case_id, "passed": len(failures) == 0, "failures": failures}


def compute_pass_power_k(trial_results: List[bool], k: int = 3) -> float:
    if k < 1:
        raise ValueError("k must be >= 1")
    if not trial_results:
        return 0.0
    p = sum(1 for r in trial_results if r) / len(trial_results)
    return round(p**k, 6)


def run_golden_suite(
    cases: List[EvalCase],
    runner_fn: Callable[[EvalCase, int], Trajectory],
    trials: int = 3,
) -> Dict[str, Any]:
    if trials < 1:
        raise ValueError("trials must be >= 1")
    case_reports: List[Dict[str, Any]] = []
    all_trial_bools: List[bool] = []
    frozen_bools: List[bool] = []

    for case in cases:
        trial_outcomes: List[bool] = []
        trial_failures: List[List[str]] = []
        for t_idx in range(trials):
            traj = runner_fn(case, t_idx)
            res = evaluate_trajectory(case, traj)
            trial_outcomes.append(res["passed"])
            trial_failures.append(res["failures"])
            all_trial_bools.append(res["passed"])
            if case.frozen:
                frozen_bools.append(res["passed"])
        case_reports.append(
            {
                "case_id": case.case_id,
                "frozen": case.frozen,
                "passed_trials": sum(1 for x in trial_outcomes if x),
                "trials": trials,
                "pass_power_k": compute_pass_power_k(trial_outcomes, k=trials),
                "failures": trial_failures,
            }
        )

    total = len(all_trial_bools)
    passed = sum(1 for x in all_trial_bools if x)
    frozen_total = len(frozen_bools)
    frozen_passed = sum(1 for x in frozen_bools if x)

    return {
        "cases": case_reports,
        "total_trials": total,
        "passed_trials": passed,
        "pass_rate": round(passed / total, 6) if total else 0.0,
        "pass_power_k": compute_pass_power_k(all_trial_bools, k=trials),
        "frozen_pass_rate": round(frozen_passed / frozen_total, 6) if frozen_total else 1.0,
        "all_frozen_passed": frozen_passed == frozen_total,
    }
