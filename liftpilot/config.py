"""Configuration and training-policy constants.

Secrets (the Groq API key) are read from the environment / a local .env file and are never written
to the database, logs or exports.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

PROJECT_NAME = "LiftPilot"
ROOT = Path(__file__).resolve().parent.parent


def _load_dotenv() -> None:
    """Load KEY=VALUE pairs from ROOT/.env without overriding real environment variables."""
    env_file = ROOT / ".env"
    if not env_file.exists():
        return
    try:
        from dotenv import load_dotenv  # type: ignore

        load_dotenv(env_file, override=False)
        return
    except ImportError:
        pass
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_dotenv()


@dataclass(frozen=True)
class Settings:
    db_path: Path
    output_dir: Path
    provider: str            # 'groq' | 'offline'
    groq_api_key: str
    groq_model: str
    groq_base_url: str
    temperature: float
    llm_timeout_s: float
    llm_max_retries: int

    @staticmethod
    def load() -> "Settings":
        key = os.environ.get("GROQ_API_KEY", "").strip()
        provider = os.environ.get("LIFTPILOT_PROVIDER", "").strip().lower()
        if not provider:
            provider = "groq" if key else "offline"
        return Settings(
            db_path=Path(os.environ.get("LIFTPILOT_DB", ROOT / "data" / "liftpilot.db")),
            output_dir=Path(os.environ.get("LIFTPILOT_OUTPUT_DIR", ROOT / "outputs")),
            provider=provider,
            groq_api_key=key,
            groq_model=os.environ.get("GROQ_MODEL", "llama-3.3-70b-versatile"),
            groq_base_url=os.environ.get("GROQ_BASE_URL", "https://api.groq.com/openai/v1"),
            temperature=float(os.environ.get("LIFTPILOT_TEMPERATURE", "0")),
            llm_timeout_s=float(os.environ.get("LIFTPILOT_LLM_TIMEOUT", "30")),
            llm_max_retries=int(os.environ.get("LIFTPILOT_LLM_RETRIES", "2")),
        )


# ---- Training policy (deterministic; the LLM can never change these numbers) -------------------
DELOAD_FACTOR = 0.90            # deload = 90 % of the reference weight, rounded to the exercise increment
SWAP_CONSERVATISM = 0.90        # a swapped-in exercise starts at 90 % of the estimated equivalent load
HISTORY_WINDOW = 3              # evidence shown to the user and the LLM = last 3 sessions per exercise
DIFFICULTY_TOO_HARD = 5         # 5/5 -> never progress
LAYOFF_DAYS = 14                # >= 14 days since last performed -> layoff rules
LAYOFF_MISSED = 2               # or >= 2 missed sessions since last performed
IMPLAUSIBLE_WEIGHT_RATIO = 0.30 # logged weight differs from planned by > 30 % -> ask before trusting it
EASY_RATING = 2                 # rating <= 2 together with a failed lift is contradictory
MAX_LOG_BYTES = 256 * 1024
MAX_LOG_ROWS = 2000
MAX_NOTE_CHARS = 200
MAX_STATE_BYTES = 8 * 1024      # bounded working-state checkpoint
MAX_REMINDER_QUESTIONS = 10

ACTIONS = ("progress", "repeat", "deload", "swap", "ask")
# When the LLM is unavailable or invalid, take the most conservative allowed action in this order.
SAFE_DEFAULT_ORDER = ("ask", "repeat", "deload", "swap", "progress")
