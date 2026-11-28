"""The pipeline runner: which steps run, the USB check, and the database backup before a sync."""
import sqlite3
import subprocess
from contextlib import closing

import pytest

import config
import run_pipeline as rp


def test_every_script_step_exists():
    for step, (_, argv) in rp.PLAN.items():
        if argv is not None:
            assert (rp.SRC / argv[0]).exists(), step


def test_default_run_spends_no_credits_and_ends_with_the_document_figures():
    steps = rp.select_steps()
    assert "search" not in steps and "submit_hyp3" not in steps
    assert steps[0] == "preprocess" and steps[-3:] == ["report", "experiments", "doc_numbers"]
    assert steps.index("forest_alerts") < steps.index("db_sync") < steps.index("evidence")
    assert rp.select_steps(with_hyp3=True)[:2] == ["search", "submit_hyp3"]


def test_pinned_runs_keep_the_committed_granule_list(tmp_path):
    assert "search" not in rp.select_steps(with_hyp3=True, pinned=True)
    assert "submit_hyp3" in rp.select_steps(with_hyp3=True, pinned=True)
    (tmp_path / "inputs.json").write_text('{"firms_start": "2022-06-01", "firms_end": "2026-11-28"}')
    assert rp.pinned_args("fetch_firms", tmp_path) == ["--start", "2022-06-01", "--end", "2026-11-28"]
    assert rp.pinned_args("fetch_s2_ict", tmp_path) == ["--manifest", str(tmp_path / "manifests" / "s2_scenes_ict.json")]
    assert rp.pinned_args("forest_alerts", tmp_path) == []


def test_every_document_experiment_exists():
    for name in rp.DOC_EXPERIMENTS:
        assert (rp.EXPERIMENTS / name).is_file(), name


def test_offline_drops_downloads():
    steps = rp.select_steps(offline=True)
    assert not [s for s in steps if s.startswith("fetch_")]
    assert "forest_alerts" in steps and "report" in steps


def test_from_to_and_only():
    assert rp.select_steps("db_sync", "evidence") == ["db_sync", "evidence"]
    assert rp.select_steps(only=["evidence", "db_sync"]) == ["db_sync", "evidence"]   # pipeline order
    with pytest.raises(SystemExit):
        rp.select_steps(only=["sync"])


def test_a_usb_step_stops_when_the_stick_is_out(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "RAW_RTC_DIR", tmp_path / "raw_rtc")      # dangling, like an unplugged USB
    ran = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: ran.append(a))
    with pytest.raises(SystemExit, match="USB"):
        rp.run_step("preprocess_ict")
    assert ran == []


def test_db_sync_backs_the_database_up_first(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    with closing(sqlite3.connect(tmp_path / "omnisar.db")) as con:
        con.execute("CREATE TABLE t (x)")
        con.execute("INSERT INTO t VALUES (1)")
        con.commit()
    calls = []

    def fake_run(cmd, cwd):
        calls.append(cmd)
        assert list(tmp_path.glob("omnisar_backup_*_before_sync.db")), "backup must exist before the sync"
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    rp.run_step("db_sync")
    assert calls and calls[0][-1] == "sync"
    (b,) = tmp_path.glob("omnisar_backup_*_before_sync.db")
    with closing(sqlite3.connect(b)) as con:
        assert con.execute("SELECT x FROM t").fetchall() == [(1,)]


def test_a_failing_step_says_where_to_resume(monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda cmd, cwd: subprocess.CompletedProcess(cmd, 2))
    with pytest.raises(SystemExit, match="--from zones"):
        rp.run_step("zones")


def test_offline_report_skips_the_llm(monkeypatch):
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda cmd, cwd: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0))
    rp.run_step("report", offline=True)
    assert calls[0][-1] == "--no-llm"
