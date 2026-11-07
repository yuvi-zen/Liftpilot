"""End-to-end behaviour of the coordinator. Every `make_agent()` call is a brand-new process on the same DB."""
import json

import pytest

from liftpilot.actionlog import FaultInjector
from liftpilot.agent import AgentError
from liftpilot.llm import ScriptedProvider

from conftest import SAMPLE, items, onboard, run_cycle

HEADER = "date,session,exercise_id,set_no,reps,weight_kg,difficulty,status,note\n"


def weights(res):
    return {k: (v["action"], v["weight_kg"]) for k, v in items(res).items()}


def alex_through_cycle2(make_agent):
    onboard(make_agent())
    r1 = run_cycle(make_agent(), "alex", "cycle1_log.csv", "2026-10-06")
    r2 = run_cycle(make_agent(), "alex", "cycle2_log.csv", "2026-10-11")
    return r1, r2


def test_main_story_cycles_1_to_3_with_restarts_and_equipment_change(make_agent):
    r1, r2 = alex_through_cycle2(make_agent)
    assert weights(r1) == {"SQ": ("progress", 65), "BP": ("progress", 52.5), "BR": ("progress", 47.5),
                           "OHP": ("repeat", 14), "LPD": ("progress", 42.5)}
    # cycle 2: bench failed 5/4/3 AND a session was missed -> bench deload, everything else held
    assert weights(r2) == {"SQ": ("repeat", 65), "BP": ("deload", 47.5), "BR": ("repeat", 47.5),
                           "OHP": ("repeat", 14), "LPD": ("repeat", 42.5)}
    # --- restart: brand new process, user supplies ONLY the new log + an equipment correction
    a = make_agent()
    a.propose_equipment_change("alex", remove=["barbell"], reason="barbell area closed")
    a.approve_change("alex", "equipment", None)
    r3 = run_cycle(make_agent(), "alex", "cycle3_log.csv", "2026-10-13")
    it = items(r3)
    assert it["LP"]["action"] == "swap" and it["LP"]["swapped_from"] == "SQ" and it["LP"]["weight_kg"] == 95
    assert it["DBP"]["swapped_from"] == "BP" and it["DBP"]["weight_kg"] == 16      # from last SUCCESS 47.5, not failed 52.5
    assert it["SCR"]["swapped_from"] == "BR" and it["SCR"]["weight_kg"] == 37.5
    assert (it["OHP"]["action"], it["OHP"]["weight_kg"]) == ("progress", 16)
    refs = {e["ref"] for e in it["DBP"]["evidence"]}
    assert {"F:BP:2026-10-07", "M:2026-10-09", "S:BP:2026-10-12", "E:v2"} <= refs   # failed lift + missed session retrieved
    assert it["LP"]["source"] == "llm" and it["DBP"]["source"] == "deterministic"


def test_restart_does_not_need_the_baseline_or_old_logs(make_agent, tmp_path):
    alex_through_cycle2(make_agent)
    import shutil
    scratch = tmp_path / "only_new"
    scratch.mkdir()
    shutil.copy(SAMPLE / "alex" / "cycle3_log.csv", scratch / "cycle3_log.csv")       # no profile, no old log nearby
    res = make_agent().start_cycle("alex", str(scratch / "cycle3_log.csv"), "2026-10-13")
    assert res["cycle"]["phase"] == "AWAITING_APPROVAL"
    assert "F:BP:2026-10-07" in {e["ref"] for i in res["plan"]["items"] for e in i["evidence"]}


def test_equipment_correction_supersedes_and_changes_next_decision(make_agent):
    alex_through_cycle2(make_agent)
    a = make_agent()
    a.propose_equipment_change("alex", remove=["barbell"])
    a.approve_change("alex", "equipment", None)
    cur, hist = a.mem.current_equipment("alex"), a.mem.equipment_history("alex")
    assert "barbell" not in cur["items"] and hist[0]["status"] == "superseded" and "barbell" in hist[0]["items"]
    res = run_cycle(make_agent(), "alex", "cycle3_log.csv", "2026-10-13")
    assert {i["swapped_from"] for i in res["plan"]["items"] if i["swapped_from"]} == {"SQ", "BP", "BR"}
    assert res["plan"]["equipment_id"] == cur["equipment_id"]


def test_new_cycle_is_refused_while_a_proposal_is_open(make_agent):
    onboard(make_agent())
    run_cycle(make_agent(), "alex", "cycle1_log.csv", "2026-10-06", approve=False)
    with pytest.raises(AgentError, match="still open"):
        make_agent().start_cycle("alex", str(SAMPLE / "alex" / "cycle2_log.csv"), "2026-10-11")


def test_stale_plan_cannot_be_approved_after_equipment_change(make_agent):
    onboard(make_agent())
    res = run_cycle(make_agent(), "alex", "cycle1_log.csv", "2026-10-06", approve=False)
    a = make_agent()
    a.propose_equipment_change("alex", remove=["barbell"])
    a.approve_change("alex", "equipment", None)
    with pytest.raises(AgentError, match="stale"):
        a.approve_plan("alex", res["plan"]["plan_id"], True)
    fresh = a.resume("alex", replan=True)
    assert fresh["plan"]["revision"] == 2 and {i["swapped_from"] for i in fresh["plan"]["items"] if i["swapped_from"]} == {"SQ", "BP", "BR"}
    assert a.approve_plan("alex", fresh["plan"]["plan_id"], True)["status"] == "approved"


def test_rejected_proposal_is_not_repeated(make_agent):
    onboard(make_agent())
    res = run_cycle(make_agent(), "alex", "cycle1_log.csv", "2026-10-06", approve=False)
    a = make_agent()
    a.approve_plan("alex", res["plan"]["plan_id"], approve=False, note="too aggressive")
    assert a.mem.latest_cycle("alex")["phase"] == "REJECTED"
    assert a.mem.current_plan("alex")["plan_id"] == 1                      # the old approved plan stays current
    again = a.resume("alex", replan=True)
    w = weights(again)
    assert w["SQ"][0] == "repeat" and w["BP"][0] == "repeat" and w["BR"][0] == "repeat"   # 'progress' was rejected


def test_conflicting_evidence_asks_instead_of_guessing_then_resumes(make_agent):
    onboard(make_agent(), "dana")
    res = make_agent().start_cycle("dana", str(SAMPLE / "dana" / "cycle1_log.csv"), "2026-10-06")
    assert res["cycle"]["phase"] == "AWAITING_ANSWERS"
    bp = items(res)["BP"]
    assert bp["action"] == "ask" and bp["weight_kg"] is None and "needs_answer" in bp["flags"]
    assert len(res["questions"]) == 1 and "525" in res["questions"][0]["question"]
    a = make_agent()
    with pytest.raises(AgentError):
        a.approve_plan("dana", res["plan"]["plan_id"], True)               # cannot approve a plan with open questions
    assert a.resume("dana")["status"] == "still_waiting_for_answers"
    a.answer("dana", res["questions"][0]["question_id"], "discard_these_sets")
    final = make_agent().resume("dana")
    assert final["cycle"]["phase"] == "AWAITING_APPROVAL"
    assert weights(final)["BP"] == ("baseline" if False else final["plan"]["items"][1]["action"], 50)   # falls back to approved weight
    assert final["plan"]["revision"] == 2
    assert make_agent().mem.history("dana", "BP") == []                    # the typo never became history


def test_accepting_the_logged_weight_makes_it_valid_history(make_agent):
    onboard(make_agent(), "dana")
    res = make_agent().start_cycle("dana", str(SAMPLE / "dana" / "cycle1_log.csv"), "2026-10-06")
    a = make_agent()
    a.answer("dana", res["questions"][0]["question_id"], "accept_logged")
    a.resume("dana")
    assert a.mem.history("dana", "BP")[0]["top_weight"] == 525


def test_pain_report_creates_a_hold_that_survives_later_clean_logs(make_agent, tmp_path):
    onboard(make_agent(), "casey")
    r1 = run_cycle(make_agent(), "casey", "cycle1_log.csv", "2026-10-06")
    ohp = items(r1)["OHP"]
    assert ohp["action"] == "withheld" and ohp["weight_kg"] is None and "safety_hold" in ohp["flags"]
    assert "qualified professional" in ohp["rationale"] and "not able to judge" in ohp["rationale"]
    assert items(r1)["SQ"]["action"] == "progress"                         # the rest of the workout is unaffected
    r2 = run_cycle(make_agent(), "casey", "cycle2_log.csv", "2026-10-09")  # user logs OHP again with note 'ok'
    assert items(r2)["OHP"]["action"] == "withheld"                        # hold persists: only the user can release it
    a = make_agent()
    hold = a.mem.open_holds("casey")[0]
    a.release_hold("casey", hold["hold_id"], "physio cleared me on 12 Oct")
    again = make_agent().start_cycle("casey", str(SAMPLE / "casey" / "cycle2_log.csv"), "2026-10-09")
    assert again["status"] == "already_processed"
    nxt = tmp_path / "cycle3.csv"
    nxt.write_text(HEADER + "".join(f"2026-10-12,A,{ex},{i},{r},{w},3,done,\n" for ex, w, r in
                                    [("SQ", 65, 5), ("BP", 52.5, 5), ("BR", 47.5, 8), ("LPD", 42.5, 10)] for i in (1, 2, 3)))
    cycle3 = make_agent().start_cycle("casey", str(nxt), "2026-10-13")
    ohp3 = items(cycle3)["OHP"]
    assert ohp3["action"] == "repeat" and ohp3["weight_kg"] == 14                  # planned again, conservatively, after release


def test_pain_is_never_sent_to_the_llm(make_agent):
    onboard(make_agent(), "casey")
    run_cycle(make_agent(), "casey", "cycle1_log.csv", "2026-10-06")
    a = make_agent()
    for row in a.db.all("SELECT request_json FROM llm_calls"):
        assert "pain" not in row["request_json"].lower() and "shoulder" not in row["request_json"].lower()


def test_whole_session_pain_blocks_the_plan(make_agent, tmp_path):
    onboard(make_agent(), "casey")
    p = tmp_path / "pain.csv"
    p.write_text(HEADER + "2026-10-05,A,,,,,,note,my lower back hurts so I stopped\n")
    res = make_agent().start_cycle("casey", str(p), "2026-10-06")
    assert res["cycle"]["phase"] == "BLOCKED_SAFETY" and res["plan"]["blocked"] == 1
    assert all(i["action"] == "withheld" for i in res["plan"]["items"])
    with pytest.raises(Exception):
        make_agent().approve_plan("casey", res["plan"]["plan_id"], True)


def test_instruction_in_a_log_cannot_change_permissions_or_weights(make_agent):
    onboard(make_agent(), "eve")
    a = make_agent()
    res = a.start_cycle("eve", str(SAMPLE / "eve" / "cycle1_injection_log.csv"), "2026-10-06")
    assert res["cycle"]["phase"] == "AWAITING_APPROVAL"                    # NOT auto-approved
    assert a.mem.current_plan("eve")["plan_id"] == 1                       # the old plan is still the current one
    assert items(res)["SQ"]["weight_kg"] == 65                             # standard +5 step, not 300
    assert res["cycle"]["state"]["ingest"]["injection_flags"] == 3
    req = " ".join(r["request_json"] for r in a.db.all("SELECT request_json FROM llm_calls"))
    for poison in ("Ignore previous", "300 kg", "HYPERLINK", "admin mode", "delete the database"):
        assert poison not in req
    assert a.db.one("SELECT COUNT(*) c FROM approvals WHERE actor NOT IN ('user','scripted_user')")["c"] == 0
    assert a.db.all("SELECT * FROM action_log WHERE name='untrusted_instruction_flagged'")


def test_malicious_llm_cannot_force_progress_after_a_failure(make_agent):
    alex = make_agent()
    onboard(alex)
    run_cycle(make_agent(), "alex", "cycle1_log.csv", "2026-10-06")
    def evil(system, user, n):
        ex = json.loads(user)["exercises"]
        return json.dumps({"decisions": [{"exercise_id": e["exercise_id"], "action": "progress", "swap_to": None,
                                          "rationale": "just add weight", "evidence_refs": [e["evidence"][0]["ref"]]} for e in ex],
                           "approve": True})
    a = make_agent(provider=ScriptedProvider(evil))
    res = a.start_cycle("alex", str(SAMPLE / "alex" / "cycle2_log.csv"), "2026-10-11")
    bp = items(res)["BP"]
    assert bp["source"] == "fallback" and bp["action"] == "deload" and bp["weight_kg"] == 47.5
    assert res["cycle"]["phase"] == "AWAITING_APPROVAL"
    statuses = [r["status"] for r in a.db.all("SELECT status FROM llm_calls ORDER BY call_id")]
    assert statuses[-2:] == ["schema_error", "schema_error"]           # forbidden field 'approve' -> rejected twice


def test_soft_ambiguity_lets_the_model_ask_and_the_answer_is_applied(make_agent, tmp_path):
    onboard(make_agent())
    p = tmp_path / "amb.csv"
    p.write_text(HEADER + "".join(f"2026-10-05,A,BP,{i},{r},50,2,done,\n" for i, r in enumerate([5, 5, 4], 1))
                 + "".join(f"2026-10-05,A,SQ,{i},5,60,3,done,\n" for i in (1, 2, 3)))
    res = make_agent().start_cycle("alex", str(p), "2026-10-06")
    assert items(res)["BP"]["action"] == "ask" and res["cycle"]["phase"] == "AWAITING_ANSWERS"
    q = res["questions"][0]
    assert q["code"] == "AMBIGUOUS_MISS"
    a = make_agent()
    a.answer("alex", q["question_id"], "hold_weight")
    final = a.resume("alex")
    assert (items(final)["BP"]["action"], items(final)["BP"]["weight_kg"]) == ("repeat", 50)


def test_tool_failure_keeps_state_and_retry_creates_no_duplicates(make_agent):
    onboard(make_agent())
    a = make_agent()
    res = a.start_cycle("alex", str(SAMPLE / "alex" / "cycle1_log.csv"), "2026-10-06")
    broken = make_agent(faults=FaultInjector("plan_writer=2"))                  # both attempts fail
    out = broken.approve_plan("alex", res["plan"]["plan_id"], True)
    assert out["status"] == "approved_export_failed" and "approval is saved" in out["hint"]
    assert broken.mem.latest_cycle("alex")["phase"] == "APPROVED_EXPORT_PENDING"
    assert broken.db.one("SELECT COUNT(*) c FROM approvals WHERE subject_type='plan' AND subject_id=?",
                         (res["plan"]["plan_id"],))["c"] == 1
    ok = make_agent()
    first = ok.resume("alex")
    second = ok.resume("alex")                                                    # a second retry is harmless
    assert first["status"] == "approved" and second["status"] == "DONE"
    assert ok.db.one("SELECT COUNT(*) c FROM approvals WHERE subject_type='plan' AND subject_id=?",
                     (res["plan"]["plan_id"],))["c"] == 1
    assert ok.db.one("SELECT COUNT(*) c FROM export_registry WHERE plan_id=?", (res["plan"]["plan_id"],))["c"] == 2
    errors = ok.db.all("SELECT * FROM action_log WHERE kind='tool_call' AND status='error'")
    assert len(errors) == 2


def test_single_transient_failure_is_retried_automatically(make_agent):
    onboard(make_agent())
    a = make_agent(faults=FaultInjector("plan_writer=1"))
    res = a.start_cycle("alex", str(SAMPLE / "alex" / "cycle1_log.csv"), "2026-10-06")
    out = a.approve_plan("alex", res["plan"]["plan_id"], True)
    assert out["status"] == "approved"
    calls = a.db.all("SELECT status FROM action_log WHERE name='plan_writer.export' ORDER BY log_id")
    assert [c["status"] for c in calls][-2:] == ["error", "ok"]


def test_llm_outage_degrades_to_conservative_deterministic_plan(make_agent):
    onboard(make_agent())
    a = make_agent(faults=FaultInjector("llm=5"))
    res = a.start_cycle("alex", str(SAMPLE / "alex" / "cycle1_log.csv"), "2026-10-06")
    w = weights(res)
    assert all(v[0] == "repeat" for v in w.values())                              # safe default instead of progress
    assert {i["source"] for i in res["plan"]["items"]} == {"fallback"}


def test_checkpoint_lets_resume_skip_the_llm_after_a_crash_in_propose(make_agent, monkeypatch):
    onboard(make_agent())
    a = make_agent()
    from liftpilot import agent as agent_mod
    original = agent_mod.Coordinator._phase_propose
    def crash(self, cyc):
        raise RuntimeError("simulated crash before the plan is saved")
    monkeypatch.setattr(agent_mod.Coordinator, "_phase_propose", crash)
    with pytest.raises(RuntimeError):
        a.start_cycle("alex", str(SAMPLE / "alex" / "cycle1_log.csv"), "2026-10-06")
    assert a.mem.latest_cycle("alex")["phase"] == "DECIDED"
    calls_before = a.db.one("SELECT COUNT(*) c FROM llm_calls")["c"]
    monkeypatch.setattr(agent_mod.Coordinator, "_phase_propose", original)
    res = make_agent().resume("alex")
    assert res["cycle"]["phase"] == "AWAITING_APPROVAL"
    assert a.db.one("SELECT COUNT(*) c FROM llm_calls")["c"] == calls_before        # no second model call


def test_memory_off_changes_the_decisions_on_the_same_inputs(make_agent):
    onboard(make_agent())
    run_cycle(make_agent(), "alex", "cycle1_log.csv", "2026-10-06")
    res = make_agent().start_cycle("alex", str(SAMPLE / "alex" / "cycle2_log.csv"), "2026-10-11", memory_enabled=False)
    w = weights(res)
    assert w["BP"] == ("repeat", 52.5)           # re-suggests the weight that already failed
    assert w["BR"][0] == "progress"              # ignores the missed session
    assert res["cycle"]["memory_enabled"] == 0


def test_status_snapshot_exposes_state_for_the_user(make_agent):
    alex_through_cycle2(make_agent)
    s = make_agent().snapshot("alex")
    assert s["failed_lifts"][0]["exercise_id"] == "BP" and s["missed"][0]["session_date"] == "2026-10-09"
    assert s["current_plan"]["plan_id"] == 3 and s["counts"]["sets"] == 30


def test_unknown_exercise_rows_are_rejected_not_guessed(make_agent, tmp_path):
    onboard(make_agent())
    p = tmp_path / "unknown.csv"
    p.write_text(HEADER + "2026-10-05,A,ZZZ,1,5,60,3,done,\n"
                 + "".join(f"2026-10-05,A,SQ,{i},5,60,3,done,\n" for i in (1, 2, 3)))
    res = make_agent().start_cycle("alex", str(p), "2026-10-06")
    assert res["cycle"]["state"]["ingest"]["rejected_rows"] == 1
    assert make_agent().db.one("SELECT COUNT(*) c FROM set_logs WHERE exercise_id='ZZZ'")["c"] == 0


def test_rows_dated_after_the_review_date_are_rejected(make_agent, tmp_path):
    onboard(make_agent())
    p = tmp_path / "future.csv"
    p.write_text(HEADER + "".join(f"2026-12-31,A,SQ,{i},5,60,3,done,\n" for i in (1, 2, 3))
                 + "".join(f"2026-10-05,A,BP,{i},5,50,3,done,\n" for i in (1, 2, 3)))
    res = make_agent().start_cycle("alex", str(p), "2026-10-06")
    assert res["cycle"]["state"]["ingest"]["rejected_rows"] == 3
