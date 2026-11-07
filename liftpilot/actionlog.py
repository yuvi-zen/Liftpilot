"""Append-only action log, fault injection and the tool registry (logging, retry, idempotency)."""
from __future__ import annotations

import os
import time
from typing import Any, Callable

from .db import Database
from .util import jdumps, utc_now


class ToolError(Exception):
    """A tool failed and the failure is NOT expected to go away on retry."""


class TransientToolError(ToolError):
    """A tool failed in a way that is worth retrying (I/O hiccup, rate limit, simulated fault)."""


class ActionLog:
    """Every tool call, memory read/write, LLM call, decision, approval and error goes here with a timestamp."""

    def __init__(self, db: Database):
        self.db = db

    def log(self, kind: str, name: str, *, status: str = "ok", user_id: str | None = None,
            cycle_id: int | None = None, actor: str = "agent", detail: Any = None,
            idempotency_key: str | None = None, latency_ms: float | None = None) -> int:
        cur = self.db.execute(
            "INSERT INTO action_log(ts,user_id,cycle_id,actor,kind,name,status,idempotency_key,latency_ms,detail_json)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (utc_now(), user_id, cycle_id, actor, kind, name, status, idempotency_key,
             None if latency_ms is None else round(latency_ms, 2),
             None if detail is None else jdumps(detail)[:4000]),
        )
        return cur.lastrowid

    def tail(self, user_id: str, n: int = 30):
        rows = self.db.all(
            "SELECT * FROM action_log WHERE user_id=? ORDER BY log_id DESC LIMIT ?", (user_id, n))
        return list(reversed(rows))


class FaultInjector:
    """Simulated failures for the 'tool failure and retry' scenario.

    LIFTPILOT_FAULTS="plan_writer=3,llm=1" makes the first 3 plan_writer calls and the first LLM call fail
    inside this process. The count is per process on purpose: a retry in a new process succeeds.
    """

    def __init__(self, spec: str = ""):
        self.remaining: dict[str, int] = {}
        for part in filter(None, (p.strip() for p in spec.split(","))):
            name, _, count = part.partition("=")
            self.remaining[name.strip()] = int(count or 1)

    @classmethod
    def from_env(cls) -> "FaultInjector":
        return cls(os.environ.get("LIFTPILOT_FAULTS", ""))

    def check(self, point: str) -> None:
        left = self.remaining.get(point, 0)
        if left > 0:
            self.remaining[point] = left - 1
            raise TransientToolError(f"simulated fault at '{point}' ({left - 1} more to come)")


class ToolRegistry:
    """Single choke point for tool use: timestamps, latency, errors, retries and fault injection.

    `idempotency_key` is written to the log so a repeated call can be recognised as a duplicate.
    """

    def __init__(self, log: ActionLog, faults: FaultInjector | None = None, max_attempts: int = 2,
                 backoff_s: float = 0.0):
        self.log = log
        self.faults = faults or FaultInjector()
        self.max_attempts = max_attempts
        self.backoff_s = backoff_s

    def call(self, tool: str, op: str, fn: Callable[[], Any], *, user_id: str | None = None,
             cycle_id: int | None = None, idempotency_key: str | None = None, detail: Any = None) -> Any:
        name = f"{tool}.{op}"
        last_exc: Exception | None = None
        for attempt in range(1, self.max_attempts + 1):
            started = time.perf_counter()
            try:
                self.faults.check(tool)
                result = fn()
            except TransientToolError as exc:
                last_exc = exc
                self.log.log("tool_call", name, status="error", user_id=user_id, cycle_id=cycle_id,
                             idempotency_key=idempotency_key,
                             latency_ms=(time.perf_counter() - started) * 1000,
                             detail={"attempt": attempt, "error": str(exc), "transient": True})
                if attempt < self.max_attempts:
                    time.sleep(self.backoff_s)
                continue
            except Exception as exc:  # non-transient: log and raise immediately
                self.log.log("tool_call", name, status="error", user_id=user_id, cycle_id=cycle_id,
                             idempotency_key=idempotency_key,
                             latency_ms=(time.perf_counter() - started) * 1000,
                             detail={"attempt": attempt, "error": f"{type(exc).__name__}: {exc}", "transient": False})
                raise
            self.log.log("tool_call", name, status="ok", user_id=user_id, cycle_id=cycle_id,
                         idempotency_key=idempotency_key,
                         latency_ms=(time.perf_counter() - started) * 1000,
                         detail={"attempt": attempt, **(detail or {})})
            return result
        assert last_exc is not None
        raise last_exc
