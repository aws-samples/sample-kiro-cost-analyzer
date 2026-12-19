"""Tests for scripts/usage_report.py (Excel usage report builder)."""
import importlib.util
from pathlib import Path

import pytest

pytest.importorskip("xlsxwriter")
openpyxl = pytest.importorskip("openpyxl")

_SPEC = importlib.util.spec_from_file_location(
    "usage_report", Path(__file__).resolve().parents[1] / "scripts" / "usage_report.py"
)
usage_report = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(usage_report)

USERS = [
    {"userId": "u1", "displayName": "Ana", "userName": "ana@example.com", "subscriptionTier": "PRO", "lastActiveDate": "2026-12-18"},
    {"userId": "u2", "displayName": '=HYPERLINK("x")', "userName": "b@example.com", "subscriptionTier": "PRO_PLUS", "lastActiveDate": ""},
]
DAILY = {
    "u1": [
        {"date": "2026-10-20", "credits": 10.5, "messages": 3, "interactions": 4, "overageCredits": 0},
        {"date": "2026-12-01", "credits": 5, "messages": 1, "interactions": 1, "overageCredits": 1},
    ],
    "u2": [{"date": "2026-11-30", "credits": 100, "messages": 10, "interactions": 9, "overageCredits": 0}],
}
INPUTS = {"users": USERS, "daily": DAILY, "account": {"timeline": []}}


def test_months_between_is_contiguous_across_years():
    assert usage_report.months_between("2026-11-15", "2027-02-01") == ["2026-11", "2026-12", "2027-01", "2027-02"]


def test_aggregate_keeps_every_row_once():
    months = usage_report.months_between("2026-10-01", "2026-12-31")
    rows = usage_report.aggregate(INPUTS, months)
    assert sum(r["credits"] for r in rows) == pytest.approx(115.5)
    by_id = {r["userId"]: r for r in rows}
    assert by_id["u1"]["monthly"]["2026-10"]["credits"] == pytest.approx(10.5)
    assert by_id["u1"]["monthly"]["2026-12"]["overage"] == pytest.approx(1)
    assert rows[0]["userId"] == "u2"  # sorted by credits, descending


def test_workbook_round_trip_and_area_totals(tmp_path):
    months = usage_report.months_between("2026-10-01", "2026-12-31")
    rows = usage_report.aggregate(INPUTS, months)
    out = tmp_path / "report.xlsx"
    usage_report.write_workbook(str(out), rows, months, INPUTS, {"u1": "Finance", "u2": "Data & Analytics"},
                                "2026-10-01", "2026-12-31")
    assert usage_report.read_areas(str(out)) == {"u1": "Finance", "u2": "Data & Analytics"}

    wb = openpyxl.load_workbook(out)
    assert wb.sheetnames == ["Summary", "Users", "Credits by month", "Messages by month", "By area"]
    assert "current plan, not a history" in wb["Users"]["D1"].comment.text
    summary_text = [str(c.value) for row in wb["Summary"].iter_rows() for c in row if c.value]
    assert usage_report.TIER_NOTE in summary_text
    # Text from the API is stored as text, never as a formula.
    users = wb["Users"]
    assert users.cell(row=3, column=2).data_type == "s"

    cached = openpyxl.load_workbook(out, data_only=True)["By area"]
    values = {row[0]: row[1:] for row in cached.iter_rows(min_row=2, values_only=True) if row[0]}
    assert values["Finance"][-1] == pytest.approx(15.5)
    assert values["Data & Analytics"][-1] == pytest.approx(100)
    assert values["Unassigned"][-1] == pytest.approx(0)
    assert values["Total"][-1] == pytest.approx(115.5)


def test_prompt_date_accepts_default_and_repeats_until_valid(monkeypatch, capsys):
    answers = iter(["", "2026-13-01", "not a date", "2026-08-01"])
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers))
    assert usage_report.prompt_date("Start date", "2026-07-01") == "2026-07-01"  # Enter -> default
    assert usage_report.prompt_date("Start date", "2026-07-01") == "2026-08-01"  # skips two invalid answers
    assert capsys.readouterr().out.count("Please use the format") == 2


def test_prompt_date_rejects_end_before_start(monkeypatch, capsys):
    answers = iter(["2026-07-01", "2026-09-30"])
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers))
    assert usage_report.prompt_date("End date", "2026-12-19", minimum="2026-08-01") == "2026-09-30"
    assert "cannot be before 2026-08-01" in capsys.readouterr().out
