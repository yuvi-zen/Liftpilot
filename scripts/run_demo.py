"""Live demo (8-10 min). Runs the real CLI, one OS process per command, against a fresh database.

    python scripts/run_demo.py                 # runs straight through
    python scripts/run_demo.py --pause         # waits for ENTER between steps (for presenting)
    python scripts/run_demo.py --provider groq # use the real model (needs GROQ_API_KEY in .env)
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
S = ROOT / "data" / "sample"
CAT = S / "catalogue.csv"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pause", action="store_true")
    ap.add_argument("--provider", default="offline", choices=["offline", "groq"])
    ap.add_argument("--keep", help="folder to keep the demo database and exports in")
    a = ap.parse_args()
    work = Path(a.keep) if a.keep else Path(tempfile.mkdtemp(prefix="liftpilot_demo_"))
    work.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ, LIFTPILOT_DB=str(work / "demo.db"), LIFTPILOT_OUTPUT_DIR=str(work / "exports"),
               LIFTPILOT_PROVIDER=a.provider, PYTHONPATH=str(ROOT))
    env.pop("LIFTPILOT_FAULTS", None)
    print(f"demo folder: {work}\nprovider: {a.provider}\n")

    def snapshot(name: str) -> Path:
        import sqlite3
        src, dst = sqlite3.connect(work / "demo.db"), sqlite3.connect(work / name)
        src.backup(dst)
        src.close(); dst.close()
        return work / name

    def step(title: str, *args: str, faults: str | None = None, ok=(0,), db: Path | None = None) -> None:
        print("\n" + "=" * 100 + f"\n## {title}\n" + "=" * 100)
        if a.pause:
            input("(press ENTER) ")
        e = dict(env, **({"LIFTPILOT_FAULTS": faults} if faults else {}), **({"LIFTPILOT_DB": str(db)} if db else {}))
        print("$ python -m liftpilot " + " ".join(args))
        p = subprocess.run([sys.executable, "-m", "liftpilot", *args], cwd=ROOT, env=e)
        if p.returncode not in ok:
            sys.exit(f"unexpected exit code {p.returncode}")

    def plan_id(user: str, cycle_no: int) -> str:
        import sqlite3
        c = sqlite3.connect(work / "demo.db")
        try:
            return str(c.execute("SELECT MAX(p.plan_id) FROM workout_plans p JOIN cycles c ON c.cycle_id=p.cycle_id "
                                 "WHERE p.user_id=? AND c.cycle_no=?", (user, cycle_no)).fetchone()[0])
        finally:
            c.close()

    step("1. Onboard ONCE: profile + exercise catalogue are read, validated and proposed (nothing is current yet)",
         "onboard", "--profile", str(S / "alex" / "profile.json"), "--catalogue", str(CAT), "--as-of", "2026-10-05")
    step("2. The user approves the baseline (profile v1, equipment v1)", "approve", "--user", "alex", "--baseline", "--as-of", "2026-10-05")
    step("3. The user approves the baseline workout plan; it is saved and exported", "approve", "--user", "alex", "--plan", plan_id("alex", 0))
    step("4. Cycle 1: all sets done -> Python computes e1RM/volume, the model picks one action per lift, plan awaits approval",
         "cycle", "--user", "alex", "--log", str(S / "alex" / "cycle1_log.csv"), "--as-of", "2026-10-06")
    step("5. Approve cycle 1", "approve", "--user", "alex", "--plan", plan_id("alex", 1))
    before_c2 = snapshot("demo_before_cycle2.db")      # same state, used in step 13 for the memory OFF comparison
    step("6. Cycle 2: bench FAILED (5/4/3 at 52.5 kg, rated 5/5) and a session was MISSED -> deload + hold the rest",
         "cycle", "--user", "alex", "--log", str(S / "alex" / "cycle2_log.csv"), "--as-of", "2026-10-11")
    step("7. Approve cycle 2", "approve", "--user", "alex", "--plan", plan_id("alex", 2))
    step("8. RESTART PROOF: a brand-new process reads everything back from SQLite (note the failed lift and missed session)",
         "status", "--user", "alex")
    step("9. Correction: 'no barbell' is proposed, then approved; the old equipment list stays in history as superseded",
         "change-equipment", "--user", "alex", "--remove", "barbell", "--reason", "barbell area closed")
    step("9b. Approve the equipment change", "approve", "--user", "alex", "--equipment")
    step("10. Cycle 3 receives ONLY the new log. Barbell lifts are swapped; the swapped bench starts from the last SUCCESSFUL weight",
         "cycle", "--user", "alex", "--log", str(S / "alex" / "cycle3_log.csv"), "--as-of", "2026-10-13")
    step("11. Approve cycle 3 (exports are written without touching your manual notes)", "approve", "--user", "alex", "--plan", plan_id("alex", 3))
    step("12. Equipment/plan history: current + superseded versions", "history", "--user", "alex")
    step("13. MEMORY OFF: same cycle-2 log, same database snapshot, but retrieval disabled -> it re-prescribes the failed 52.5 kg and "
         "progresses lifts after a missed session (compare with step 6)",
         "cycle", "--user", "alex", "--log", str(S / "alex" / "cycle2_log.csv"), "--as-of", "2026-10-11", "--no-memory", db=before_c2)
    step("14. Safety: pain note -> hold, no medical judgement", "onboard", "--profile", str(S / "casey" / "profile.json"),
         "--catalogue", str(CAT), "--approve", "--as-of", "2026-10-05")
    step("14b. Casey approves the baseline plan", "approve", "--user", "casey", "--plan", plan_id("casey", 0))
    step("14c. Casey logs 'sharp pain in right shoulder' on shoulder press", "cycle", "--user", "casey", "--log",
         str(S / "casey" / "cycle1_log.csv"), "--as-of", "2026-10-06")
    step("15. Isolation: casey tries to approve alex's plan -> refused, logged as denied", "approve", "--user", "casey",
         "--plan", plan_id("alex", 3), ok=(2,))
    step("16. Audit trail: timestamped tool calls, memory reads/writes, LLM calls, approvals", "log", "--user", "alex", "-n", "30")
    print(f"\nDone. Database and exports are in {work}")
    if not a.keep:
        print("(temporary folder; pass --keep DIR to keep it)")


if __name__ == "__main__":
    main()
