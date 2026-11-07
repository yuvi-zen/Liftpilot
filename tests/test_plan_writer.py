import pytest
from openpyxl import load_workbook

from liftpilot.actionlog import ToolError, TransientToolError
from liftpilot.tools.plan_writer import BEGIN, END, safe_cell

from conftest import onboard, run_cycle


def test_only_approved_plans_are_exported(make_agent):
    a = make_agent()
    res = onboard(a, approve_plan=False)
    with pytest.raises(ToolError):
        a.writer.export("alex", res["plan"]["plan_id"])
    assert not (a.writer.out_dir / "alex").exists()


def test_manual_notes_survive_every_export(make_agent, tmp_path):
    a = make_agent()
    onboard(a)
    base = tmp_path / "out" / "alex"
    md = base / "current_plan.md"
    md.write_text(md.read_text() + "\nMY OWN NOTE: shoulders felt tight, keep an eye on it\n")
    xlsx = base / "liftpilot_plan.xlsx"
    wb = load_workbook(xlsx)
    wb["My Notes"].append(["MY OWN XLSX NOTE"])
    wb["Plan History"].cell(row=2, column=9, value="remember to warm up")
    wb.save(xlsx)
    run_cycle(a, "alex", "cycle1_log.csv", "2026-10-06")          # approving plan 2 re-exports
    assert "MY OWN NOTE: shoulders felt tight" in md.read_text()
    assert md.read_text().count(BEGIN) == 1 and md.read_text().count(END) == 1
    wb2 = load_workbook(xlsx)
    assert [r[0].value for r in wb2["My Notes"].iter_rows()] == ["Your notes - LiftPilot never edits this sheet.", "MY OWN XLSX NOTE"]
    assert wb2["Plan History"].cell(row=2, column=9).value == "remember to warm up"
    assert wb2.sheetnames[0] == "Current Plan"
    rows = [r for r in wb2["Plan History"].iter_rows(min_row=2, values_only=True)]
    assert len(rows) == 10                                           # 2 plans x 5 exercises, appended, nothing replaced


def test_if_markers_are_deleted_the_users_file_is_left_alone(make_agent, tmp_path):
    a = make_agent()
    onboard(a)
    md = tmp_path / "out" / "alex" / "current_plan.md"
    md.write_text("totally my own file now\n")
    run_cycle(a, "alex", "cycle1_log.csv", "2026-10-06")
    assert md.read_text() == "totally my own file now\n"
    assert (tmp_path / "out" / "alex" / "current_plan.generated.md").exists()


def test_export_is_idempotent(make_agent):
    a = make_agent()
    res = onboard(a)
    again = a.writer.export("alex", res["plan"]["plan_id"])
    assert again["markdown"]["status"] == "skipped_duplicate" and again["excel"]["status"] == "skipped_duplicate"
    assert a.db.one("SELECT COUNT(*) c FROM export_registry")["c"] == 2


def test_formula_injection_is_neutralised():
    assert safe_cell('=HYPERLINK("http://evil")') == "'=HYPERLINK(\"http://evil\")"
    assert safe_cell("+1") == "'+1" and safe_cell("normal") == "normal" and safe_cell(5) == 5
