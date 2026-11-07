from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from liftpilot import config  # noqa: E402
from liftpilot.actionlog import FaultInjector  # noqa: E402
from liftpilot.agent import Coordinator  # noqa: E402
from liftpilot.llm import OfflinePolicyProvider  # noqa: E402

SAMPLE = ROOT / "data" / "sample"
CATALOGUE = SAMPLE / "catalogue.csv"


def settings_for(tmp_path: Path, name: str = "t") -> config.Settings:
    return config.Settings(db_path=tmp_path / f"{name}.db", output_dir=tmp_path / "out", provider="offline",
                           groq_api_key="", groq_model="m", groq_base_url="http://localhost", temperature=0.0,
                           llm_timeout_s=1.0, llm_max_retries=0)


@pytest.fixture
def make_agent(tmp_path):
    """Factory: every call builds a NEW Coordinator (= a new process) on the same database file."""
    def _make(provider=None, faults=None, name="t"):
        return Coordinator.create(settings_for(tmp_path, name), provider=provider or OfflinePolicyProvider(),
                                  faults=faults or FaultInjector(""))
    return _make


def onboard(agent: Coordinator, user: str = "alex", as_of: str = "2026-10-05", approve_plan: bool = True) -> dict:
    agent.onboard(str(SAMPLE / user / "profile.json"), str(CATALOGUE))
    res = agent.approve_baseline(user, "user", as_of)
    if approve_plan:
        agent.approve_plan(user, res["plan"]["plan_id"], True)
    return res


def run_cycle(agent: Coordinator, user: str, log: str | Path, as_of: str, approve: bool = True, **kw) -> dict:
    path = Path(log) if Path(str(log)).is_absolute() else SAMPLE / user / log
    res = agent.start_cycle(user, str(path), as_of, **kw)
    if approve and res["cycle"]["phase"] == "AWAITING_APPROVAL":
        agent.approve_plan(user, res["plan"]["plan_id"], True)
    return res


def items(res: dict) -> dict:
    return {i["exercise_id"]: i for i in res["plan"]["items"]}
