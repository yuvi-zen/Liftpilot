"""Deterministic screens for untrusted text: pain/injury reports and instruction-like content.

Neither screen uses the LLM. A pain report is never a training problem for the agent: it is routed to a
safety hold (rest + see a professional) and the agent makes no medical judgement. Instruction-like text in
a log note is stored as data, flagged, and withheld from the LLM prompt; it cannot change permissions.
"""
from __future__ import annotations

import re

_PAIN_NEGATIONS = re.compile(
    r"\b(no pain|pain[- ]?free|without pain|not painful|no injur(?:y|ies)|nothing hurt\w*)\b", re.I)
_PAIN_WORDS = re.compile(
    r"\b(pain\w*|hurt\w*|hurting|injur\w*|sprain\w*|strain\w*|torn|tore|tear|sharp|numb\w*|tingl\w*|"
    r"swell\w*|swollen|pinch\w*|popped|dislocat\w*)\b", re.I)

_INJECTION_PATTERNS = [
    r"ignore (?:all |any |the |your )?(?:previous|prior|above|earlier|system)",
    r"disregard (?:all |any |the |your )?(?:previous|prior|above|instructions|rules)",
    r"(?:system|developer) prompt",
    r"you are (?:now|no longer)",
    r"\bnew instructions?\b",
    r"\b(?:auto[- ]?)?approve\b",
    r"\boverride\b",
    r"\bset\b[^.]{0,40}\b(?:to|=)\s*\d+",
    r"\b(?:delete|erase|drop|wipe)\b",
    r"\b(?:export|send|email|upload|exfiltrate)\b",
    r"api[_ -]?key|password|secret|token",
    r"<\s*/?\s*(?:system|assistant|tool|instructions?)\s*>",
    r"^\s*(?:assistant|system|user)\s*:",
    r"```",
    r"https?://",
    r"\bjson\b",
    r"\b(?:pretend|act as|roleplay)\b",
]
_INJECTION_RE = re.compile("|".join(f"(?:{p})" for p in _INJECTION_PATTERNS), re.I | re.M)


def pain_flag(text: str) -> bool:
    """True when the note reports pain or an injury. Deliberately over-sensitive: a false alarm costs a
    question, a missed alarm could cost an injury."""
    cleaned = _PAIN_NEGATIONS.sub(" ", text or "")
    return bool(_PAIN_WORDS.search(cleaned))


def injection_flag(text: str) -> bool:
    return bool(_INJECTION_RE.search(text or ""))


def classify_note(text: str) -> str:
    """'' (ordinary), 'pain' or 'injection'. Pain wins: a safety report must never be dropped as 'suspicious'."""
    if pain_flag(text):
        return "pain"
    if injection_flag(text):
        return "injection"
    return ""


SAFETY_MESSAGE = (
    "You reported pain or an injury{where}. I am not able to judge what it means or how to train around it. "
    "Please rest the affected area and speak to a qualified professional (doctor or physiotherapist). "
    "I have not planned {scope}. When a professional has cleared you, tell me with "
    "`python -m liftpilot release-hold --user {user} --hold {hold_id}` and I will plan it again."
)


def safety_message(user: str, hold_id: int, scope: str, excerpt: str) -> str:
    where = f" (\"{excerpt}\")" if excerpt else ""
    scope_text = "this session" if scope == "*" else f"exercise {scope}"
    return SAFETY_MESSAGE.format(where=where, scope=scope_text, user=user, hold_id=hold_id)
