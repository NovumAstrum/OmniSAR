"""report.py: figures from the DB, LLM text only if every number checks out (no network)."""
from datetime import date

import pytest

import omnisar_db as db
import report
from tests.test_omnisar_db import RULES, _forest, _urban, _zones

FRESH = {"latest_radar_scene": "2026-11-10", "latest_optical_scene": "2026-11-20", "latest_fire_data": "2026-11-19"}


@pytest.fixture
def data():
    con = db.connect(":memory:")
    db.upsert_zones(con, _zones())
    db.upsert_alerts(con, db.alerts_from_layers(_forest("high", "fire"), _urban("medium")))
    db.intersect_zones(con)
    db.open_tickets(con, RULES, today=date(2026, 10, 1))
    return report.build_report_data(con, date(2026, 11, 24), 400, freshness=FRESH)


def test_counts_come_from_the_db(data):
    assert data["new_alerts_in_period"] == 1                 # forest alert 2025-11-22 in window; D block 2024 not
    assert data["tickets_by_status"] == {"new": 1}
    assert data["overdue_tickets"] == 1                       # due 2026-10-08, still 'new' on 2026-11-24
    assert data["watchlist_entries"] == 2
    assert data["precision_from_inspections"] == "no inspections recorded yet"


def test_checklist_has_inspection_and_overdue_items(data):
    text = " ".join(data["checklist"])
    assert "possible fire damage" in text and "Acknowledge overdue ticket" in text
    assert "ticket to: Forest dept." in text and "Kohsar PS" not in text     # fire goes to the forest beat only


def test_template_report_passes_its_own_number_check(data):
    assert report.check_numbers(report.template_report(data), data) == set()


def test_invented_numbers_are_caught_ids_are_not(data):
    aid = data["new_alerts_listed"][0]["alert_id"]
    assert report.check_numbers(f"Alert {aid} burned 1.0 ha.", data) == set()
    assert report.check_numbers("About 250 ha of forest were lost.", data) == {250.0}


def test_llm_text_used_only_when_numbers_verify(data, tmp_path, monkeypatch):
    monkeypatch.setattr(report, "REPORT_DIR", tmp_path)
    full = "\n".join(f"{i}. {c}" for i, c in enumerate(data["checklist"], 1))
    good = lambda p: f"1 new alert covering 1.0 ha. Checklist:\n{full}"                     # noqa: E731
    bad = lambda p: "3 new alerts covering 12.5 ha."                                          # noqa: E731
    _, src = report.write_report(data, generator=good)
    assert src == "llm (numbers and checklist verified)"
    _, src = report.write_report(data, generator=bad)
    assert src == "template"
    _, src = report.write_report(data, generator=lambda p: None)                              # no key
    assert src == "template"


def test_prompt_forbids_new_numbers_and_blame(data):
    p = report.llm_prompt(data)
    assert "Use ONLY the facts" in p and "Do not speculate about who" in p
    assert "NOT YET ACKNOWLEDGED" in p and "Use the glossary" in p


class _R:
    def __init__(self, status, body):
        self.status_code, self._body = status, body

    def json(self):
        return self._body


def _post_seq(*replies):
    calls = []

    def post(url, **kw):
        calls.append(url.split("/models/")[1].split(":")[0])
        return replies[len(calls) - 1]
    return post, calls


def test_generate_retries_busy_then_succeeds(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    ok = _R(200, {"candidates": [{"content": {"parts": [{"text": "hello"}]}}]})
    busy = _R(503, {"error": {"status": "UNAVAILABLE", "message": "high demand"}})
    post, calls = _post_seq(busy, ok)
    assert report.generate("p", post=post, sleep=lambda s: None) == "hello"
    assert calls == ["gemini-flash-latest", "gemini-flash-latest"]


def test_generate_falls_back_to_lite_model_when_main_is_gone(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    gone = _R(404, {"error": {"status": "NOT_FOUND", "message": "no longer available"}})
    ok = _R(200, {"candidates": [{"content": {"parts": [{"text": "hi"}]}}]})
    post, calls = _post_seq(gone, ok)
    assert report.generate("p", post=post, sleep=lambda s: None) == "hi"
    assert calls == ["gemini-flash-latest", "gemini-flash-lite-latest"]


def test_generate_gives_up_cleanly(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    denied = _R(403, {"error": {"status": "PERMISSION_DENIED", "message": "free tier not available"}})
    post, calls = _post_seq(denied, denied)
    assert report.generate("p", post=post, sleep=lambda s: None) is None
    assert len(calls) == 2                       # one try per model, no retries on 403


def test_cut_off_text_is_rejected_even_with_correct_numbers(data, tmp_path, monkeypatch):
    monkeypatch.setattr(report, "REPORT_DIR", tmp_path)
    truncated = lambda p: "1 new alert covering 1.0 ha. Tickets: Forest dept"           # noqa: E731
    _, src = report.write_report(data, generator=truncated)
    assert src == "template"


def test_generate_refuses_answers_google_marks_as_cut_off(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    cut = _R(200, {"candidates": [{"finishReason": "MAX_TOKENS", "content": {"parts": [{"text": "half a rep"}]}}]})
    post, calls = _post_seq(cut, cut)
    assert report.generate("p", post=post, sleep=lambda s: None) is None


def test_withdrawn_alerts_are_not_reported_as_new():
    con = db.connect(":memory:")
    db.upsert_zones(con, _zones())
    rows = db.alerts_from_layers(_forest("high", "fire"), _urban("medium"))
    db.upsert_alerts(con, rows)
    db.retire_missing(con, [r for r in rows if r["alert_type"] == "construction"], ["forest"])  # forest gone
    db.intersect_zones(con)
    db.open_tickets(con, RULES, today=date(2026, 10, 1))
    d = report.build_report_data(con, date(2026, 11, 24), 400, freshness=FRESH)
    assert d["new_alerts_in_period"] == 0 and d["alerts_to_date"] == 1
    assert d["alerts_withdrawn_by_later_runs"] == 1
    assert "1 withdrawn by later runs" in report.template_report(d)
    assert report.check_numbers(report.template_report(d), d) == set()


def test_network_errors_do_not_wait_after_the_last_try(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    waits = []

    def down(url, **kw):
        raise ConnectionError("no route")
    assert report.generate("p", post=down, sleep=waits.append, retries=2) is None
    assert waits == [10, 20, 10, 20]             # 3 tries per model, no wait after the third
