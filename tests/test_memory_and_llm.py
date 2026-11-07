import email.message
import json
import urllib.error

import pytest

from liftpilot.actionlog import FaultInjector, ToolError, TransientToolError
from liftpilot.llm import (DecisionEngine, GroqProvider, OfflinePolicyProvider, ScriptedProvider, fallback_decision,
                           validate_batch)
from liftpilot.memory import ApprovalError, NotFound
from liftpilot.tools.log_reader import read_log

from conftest import SAMPLE, onboard, run_cycle


# ------------------------------------------------------------------------------------- memory ----------
def test_equipment_versions_supersede_and_keep_history(make_agent):
    a = make_agent()
    onboard(a)
    a.propose_equipment_change("alex", remove=["barbell"], reason="closed")
    a.approve_change("alex", "equipment", None)
    hist = a.mem.equipment_history("alex")
    assert [h["status"] for h in hist] == ["superseded", "approved"]
    assert hist[0]["superseded_at"] and "barbell" in hist[0]["items"] and "barbell" not in hist[1]["items"]
    # the database itself refuses two approved versions
    with pytest.raises(Exception):
        a.db.execute("UPDATE equipment_versions SET status='approved' WHERE equipment_id=?", (hist[0]["equipment_id"],))


def test_approval_is_idempotent_and_only_the_user_can_approve(make_agent):
    a = make_agent()
    res = onboard(a, approve_plan=False)
    pid = res["plan"]["plan_id"]
    first = a.approve_plan("alex", pid, True)
    again = a.approve_plan("alex", pid, True)
    assert first["status"] == "approved" and again["status"] == "already_decided"
    assert a.db.one("SELECT COUNT(*) c FROM approvals WHERE subject_type='plan' AND subject_id=?", (pid,))["c"] == 1
    with pytest.raises(ApprovalError):
        a.mem.decide("alex", "plan", pid, "approved", actor="agent")


def test_isolation_second_user_cannot_read_first_users_data(make_agent):
    a = make_agent()
    alex_plan = onboard(a, "alex")["plan"]["plan_id"]
    onboard(a, "sam")
    with pytest.raises(NotFound):
        a.mem.get_plan("sam", alex_plan)
    denied = a.db.all("SELECT * FROM action_log WHERE status='denied' AND user_id='sam'")
    assert len(denied) == 1
    run_cycle(a, "alex", "cycle1_log.csv", "2026-10-06")
    assert a.mem.history("sam", "SQ") == []
    assert a.mem.failed_lifts("sam") == [] and a.mem.catalogue("sam")


def test_reimporting_same_log_creates_no_duplicates(make_agent, tmp_path):
    a = make_agent()
    onboard(a)
    run_cycle(a, "alex", "cycle1_log.csv", "2026-10-06")
    before = a.mem.counts("alex")
    copy = tmp_path / "renamed_copy.csv"
    copy.write_bytes((SAMPLE / "alex" / "cycle1_log.csv").read_bytes())
    res = a.start_cycle("alex", str(copy), "2026-10-06")
    assert res["status"] == "already_processed"
    assert a.mem.counts("alex") == before
    assert a.db.one("SELECT COUNT(*) c FROM cycles WHERE user_id='alex'")["c"] == 2     # cycle 0 + cycle 1


def test_ingest_is_atomic_when_a_crash_happens_mid_write(make_agent):
    a = make_agent(faults=FaultInjector("memory_ingest=2"))               # both automatic attempts crash mid-write
    onboard(a)
    with pytest.raises(TransientToolError):
        a.start_cycle("alex", str(SAMPLE / "alex" / "cycle1_log.csv"), "2026-10-06")
    assert a.db.one("SELECT COUNT(*) c FROM set_logs")["c"] == 0          # rolled back, no half-written session
    a2 = make_agent()                                                     # new process, no fault
    res = a2.resume("alex")
    assert res["cycle"]["phase"] == "AWAITING_APPROVAL"
    assert a2.db.one("SELECT COUNT(*) c FROM set_logs")["c"] == 15        # exactly once


def test_one_mid_write_crash_is_retried_automatically_without_duplicates(make_agent):
    a = make_agent(faults=FaultInjector("memory_ingest=1"))
    onboard(a)
    res = a.start_cycle("alex", str(SAMPLE / "alex" / "cycle1_log.csv"), "2026-10-06")
    assert res["cycle"]["phase"] == "AWAITING_APPROVAL"
    assert a.db.one("SELECT COUNT(*) c FROM set_logs")["c"] == 15
    log = [r["status"] for r in a.db.all("SELECT status FROM action_log WHERE name='memory.ingest_log' ORDER BY log_id")]
    assert log == ["error", "ok"]


def test_erase_removes_everything_for_the_user_only(make_agent):
    a = make_agent()
    onboard(a, "alex"); onboard(a, "sam")
    n = a.erase("alex")
    assert n > 10
    assert not a.mem.user_exists("alex") and a.mem.user_exists("sam")
    for t in ("set_logs", "workout_plans", "approvals", "action_log"):
        assert a.db.one(f"SELECT COUNT(*) c FROM {t} WHERE user_id='alex'")["c"] == 0
    assert a.db.one("SELECT rows_deleted FROM erasure_log")["rows_deleted"] == n


def test_working_state_checkpoint_is_bounded(make_agent):
    from liftpilot.memory import bound_state
    big = {"a": ["x" * 100] * 500, "b": 1}
    out = bound_state(big)
    assert len(out.encode()) <= 8 * 1024 and json.loads(out)["truncated"] is True


# ------------------------------------------------------------------------------------- llm validation ---
def packet(allowed=("progress", "repeat"), cands=()):
    return {"exercise_id": "BP", "name": "Bench", "allowed_actions": list(allowed),
            "swap_candidates": [{"exercise_id": c, "name": c, "rank": i} for i, c in enumerate(cands, 1)],
            "evidence": [{"ref": "S:BP:2026-10-05", "text": "t"}], "signals": {}}


def reply(**kw):
    d = {"exercise_id": "BP", "action": "progress", "swap_to": None, "rationale": "ok", "evidence_refs": ["S:BP:2026-10-05"]}
    d.update(kw)
    return json.dumps({"decisions": [d]})


def test_validate_accepts_a_good_answer():
    good, errors, status = validate_batch(reply(), {"BP": packet()})
    assert status == "ok" and not errors and good["BP"].action == "progress"


@pytest.mark.parametrize("text,fragment", [
    (reply(action="deload"), "not allowed"),
    (reply(action="swap", swap_to="XX"), "not allowed"),                       # swap not in allowed
    (reply(evidence_refs=["S:NOPE"]), "unknown evidence"),
    (reply(swap_to="DBP"), "swap_to must be null"),
    (reply(exercise_id="SQ"), "not in scope"),
    ("{not json", "not valid JSON"),
    (json.dumps({"decisions": [], "approve": True}), "schema"),                # forbidden extra field
    (json.dumps({"decisions": [{"exercise_id": "BP", "action": "progress", "rationale": "x", "evidence_refs": ["S:BP:2026-10-05"],
                                "weight_kg": 500}]}), "schema"),                # the LLM may not output weights
])
def test_validate_rejects_unsafe_or_invalid_answers(text, fragment):
    good, errors, status = validate_batch(text, {"BP": packet()})
    assert not good and status != "ok" and any(fragment in e for e in errors), errors


def test_validate_swap_must_name_a_listed_candidate():
    p = packet(allowed=("swap",), cands=("DBP",))
    assert not validate_batch(reply(action="swap", swap_to="PUSHUP"), {"BP": p})[0]
    assert validate_batch(reply(action="swap", swap_to="DBP"), {"BP": p})[0]["BP"].swap_to == "DBP"


def test_fallback_is_the_most_conservative_allowed_action():
    assert fallback_decision(packet(("progress", "repeat"))).action == "repeat"
    assert fallback_decision(packet(("deload", "swap"), ("DBP",))).action == "deload"
    assert fallback_decision(packet(("swap",), ("DBP",))).swap_to == "DBP"
    assert fallback_decision(packet(("repeat", "ask"))).action == "ask"


def make_engine(a, provider):
    return DecisionEngine(provider, a.db, a.log, FaultInjector(""))


def test_engine_repairs_once_then_accepts(make_agent):
    a = make_agent()
    onboard(a)
    calls = []
    def fn(system, user, n):
        calls.append(json.loads(user))
        return "garbage" if n == 1 else reply()
    eng = make_engine(a, ScriptedProvider(fn))
    dec, src, meta = eng.decide(user_id="alex", cycle_id=None, user_ctx={}, packets={"BP": packet()})
    assert src == {"BP": "llm"} and meta["attempts"] == 2 and "previous_errors" in calls[1]
    assert [r["status"] for r in a.db.all("SELECT status FROM llm_calls ORDER BY call_id")] == ["invalid_json", "ok"]


def test_engine_falls_back_when_model_keeps_misbehaving(make_agent):
    a = make_agent()
    onboard(a)
    eng = make_engine(a, ScriptedProvider(lambda s, u, n: reply(action="deload")))     # never allowed
    dec, src, meta = eng.decide(user_id="alex", cycle_id=None, user_ctx={}, packets={"BP": packet()})
    assert src == {"BP": "fallback"} and dec["BP"].action == "repeat" and meta["fallback"] == 1


def test_engine_falls_back_when_provider_is_down(make_agent):
    a = make_agent()
    onboard(a)
    def boom(s, u, n):
        raise TransientToolError("503")
    eng = make_engine(a, ScriptedProvider(boom))
    dec, src, meta = eng.decide(user_id="alex", cycle_id=None, user_ctx={}, packets={"BP": packet()})
    assert src == {"BP": "fallback"}
    assert a.db.one("SELECT status FROM llm_calls")["status"] == "provider_error"


# ------------------------------------------------------------------------------------- groq client -------
def http_error(code, retry_after="0"):
    hdrs = email.message.Message()
    hdrs["retry-after"] = retry_after
    return urllib.error.HTTPError("http://x", code, "err", hdrs, None)


def groq(transport, retries=2):
    return GroqProvider("key", "llama-3.3-70b-versatile", "https://api.groq.com/openai/v1", 0.0, 5, retries,
                        transport=transport, sleep=lambda s: None)


def test_groq_success_parses_usage_and_sends_json_mode_with_secret_only_in_header():
    seen = {}
    def transport(url, body, headers):
        seen.update(url=url, body=body, headers=headers)
        return {"model": "llama-3.3-70b-versatile", "choices": [{"message": {"content": "{}"}}],
                "usage": {"prompt_tokens": 120, "completion_tokens": 30}}
    r = groq(transport).complete("sys", "{}")
    assert r.prompt_tokens == 120 and r.completion_tokens == 30
    assert seen["url"].endswith("/chat/completions") and seen["body"]["response_format"] == {"type": "json_object"}
    assert seen["body"]["temperature"] == 0.0 and "key" not in json.dumps(seen["body"])
    assert seen["headers"]["Authorization"] == "Bearer key"


def test_groq_retries_rate_limit_then_succeeds():
    n = {"i": 0}
    def transport(url, body, headers):
        n["i"] += 1
        if n["i"] < 3:
            raise http_error(429)
        return {"choices": [{"message": {"content": "{}"}}]}
    assert groq(transport).complete("s", "{}").text == "{}" and n["i"] == 3


def test_groq_does_not_retry_auth_errors_and_gives_up_after_limit():
    n = {"i": 0}
    def bad_key(url, body, headers):
        n["i"] += 1
        raise http_error(401)
    with pytest.raises(ToolError) as e:
        groq(bad_key).complete("s", "{}")
    assert n["i"] == 1 and not isinstance(e.value, TransientToolError)
    def always_503(url, body, headers):
        raise http_error(503)
    with pytest.raises(TransientToolError):
        groq(always_503, retries=1).complete("s", "{}")


def test_groq_requires_a_key():
    with pytest.raises(ToolError):
        GroqProvider("", "m", "http://x")


def test_offline_provider_returns_schema_valid_json_for_every_exercise(make_agent):
    a = make_agent()
    onboard(a)
    run_cycle(a, "alex", "cycle1_log.csv", "2026-10-06", approve=False)
    row = a.db.one("SELECT request_json, response_text FROM llm_calls")
    payload = json.loads(row["request_json"])
    good, errors, status = validate_batch(row["response_text"], {p["exercise_id"]: p for p in payload["exercises"]})
    assert status == "ok" and len(good) == 5
