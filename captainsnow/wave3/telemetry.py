"""Lightweight OpenTelemetry-compatible GenAI telemetry and per-task cost-cap enforcement."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional
import uuid

GEN_AI_SEMCONV_VERSION = "1.28.0"


class CostBudgetExceeded(RuntimeError):
    """Raised when cumulative task cost exceeds the configured max_cost_usd cap."""


@dataclass
class SpanRecord:
    trace_id: str
    span_id: str
    parent_span_id: Optional[str]
    name: str
    started_at: str
    ended_at: str
    duration_ms: float
    attributes: Dict[str, Any] = field(default_factory=dict)
    status: str = "ok"
    error: Optional[str] = None


class TaskTelemetry:
    """Tracks GenAI spans, token/cost totals, and append-only JSONL audit output."""

    def __init__(
        self,
        max_cost_usd: float = 1.0,
        audit_log_path: Optional[Path] = None,
        trace_id: Optional[str] = None,
    ) -> None:
        if max_cost_usd < 0:
            raise ValueError("max_cost_usd must be non-negative")
        self.max_cost_usd = float(max_cost_usd)
        self.audit_log_path = Path(audit_log_path) if audit_log_path else None
        self.trace_id = trace_id or uuid.uuid4().hex
        self._span_stack: List[str] = []
        self.spans: List[SpanRecord] = []
        self.total_cost_usd: float = 0.0
        self.total_input_tokens: int = 0
        self.total_output_tokens: int = 0

    def record_cost(self, cost_usd: float, input_tokens: int = 0, output_tokens: int = 0) -> None:
        if cost_usd < 0:
            raise ValueError("cost_usd must be non-negative")
        projected = self.total_cost_usd + float(cost_usd)
        if projected > self.max_cost_usd + 1e-12:
            raise CostBudgetExceeded(
                f"Projected cost ${projected:.6f} exceeds cap ${self.max_cost_usd:.6f}"
            )
        self.total_cost_usd = projected
        self.total_input_tokens += int(input_tokens)
        self.total_output_tokens += int(output_tokens)

    def _emit_span(self, record: SpanRecord) -> None:
        self.spans.append(record)
        if self.audit_log_path is not None:
            self.audit_log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.audit_log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(asdict(record), sort_keys=True) + "\n")
                fh.flush()

    @contextmanager
    def _span(self, name: str, attributes: Dict[str, Any]) -> Iterator[Dict[str, Any]]:
        span_id = uuid.uuid4().hex[:16]
        parent_id = self._span_stack[-1] if self._span_stack else None
        self._span_stack.append(span_id)
        t0 = datetime.now(timezone.utc)
        attrs = dict(attributes)
        attrs["gen_ai.semconv"] = GEN_AI_SEMCONV_VERSION
        status = "ok"
        err_msg: Optional[str] = None
        try:
            yield attrs
        except Exception as exc:
            status = "error"
            err_msg = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            self._span_stack.pop()
            t1 = datetime.now(timezone.utc)
            dur_ms = (t1 - t0).total_seconds() * 1000.0
            self._emit_span(
                SpanRecord(
                    trace_id=self.trace_id,
                    span_id=span_id,
                    parent_span_id=parent_id,
                    name=name,
                    started_at=t0.isoformat(),
                    ended_at=t1.isoformat(),
                    duration_ms=round(dur_ms, 3),
                    attributes=attrs,
                    status=status,
                    error=err_msg,
                )
            )

    @contextmanager
    def invoke_agent(self, agent_name: str, task_id: str) -> Iterator[Dict[str, Any]]:
        with self._span(
            f"invoke_agent {agent_name}",
            {"gen_ai.operation.name": "invoke_agent", "gen_ai.agent.name": agent_name, "dgf.task_id": task_id},
        ) as attrs:
            yield attrs

    @contextmanager
    def chat(
        self,
        model: str,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cost_usd: float = 0.0,
    ) -> Iterator[Dict[str, Any]]:
        self.record_cost(cost_usd=cost_usd, input_tokens=input_tokens, output_tokens=output_tokens)
        with self._span(
            f"chat {model}",
            {
                "gen_ai.operation.name": "chat",
                "gen_ai.request.model": model,
                "gen_ai.usage.input_tokens": int(input_tokens),
                "gen_ai.usage.output_tokens": int(output_tokens),
                "dgf.cost_usd": float(cost_usd),
            },
        ) as attrs:
            yield attrs

    @contextmanager
    def execute_tool(self, tool_name: str, args_digest: str = "") -> Iterator[Dict[str, Any]]:
        with self._span(
            f"execute_tool {tool_name}",
            {
                "gen_ai.operation.name": "execute_tool",
                "gen_ai.tool.name": tool_name,
                "dgf.args_digest": args_digest,
            },
        ) as attrs:
            yield attrs

    def summary(self) -> Dict[str, Any]:
        return {
            "trace_id": self.trace_id,
            "semconv_version": GEN_AI_SEMCONV_VERSION,
            "span_count": len(self.spans),
            "total_cost_usd": round(self.total_cost_usd, 8),
            "total_input_tokens": self.total_input_tokens,
            "total_output_tokens": self.total_output_tokens,
        }
