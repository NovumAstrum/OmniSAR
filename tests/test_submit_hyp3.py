"""
submit_hyp3.py against a fake HyP3 client (no network, no credits).

Real incident 2026-11-21: hyp3_sdk 7 returns a Batch from submit_rtc_job.
Reading .job_id crashed after the job was charged, so job state stayed empty
and a rerun would have paid again. These pin both fixes.
"""
import types

import pytest

pytest.importorskip("hyp3_sdk")
import submit_hyp3  # noqa: E402

SCENE = "S1D_IW_GRDH_1SDV_20261110T010631_20261110T010656_005398_00A4C0_E8A7"


def _g(scene=SCENE):
    return {"fileID": scene + "-GRD_HD", "sceneName": scene}


def _job(job_id, scene=SCENE, status="PENDING", resolution=20):
    return types.SimpleNamespace(job_id=job_id, status_code=status,
                                 job_parameters={"granules": [scene], "resolution": resolution})


class FakeHyP3:
    def __init__(self, existing=(), return_batch=True):
        self.existing, self.return_batch, self.submitted = list(existing), return_batch, []

    def find_jobs(self, **kw):
        return self.existing

    def submit_rtc_job(self, granule, **kw):
        self.submitted.append(granule)
        job = _job(f"job-{len(self.submitted)}", granule)
        return types.SimpleNamespace(jobs=[job]) if self.return_batch else job


@pytest.fixture(autouse=True)
def _no_disk_no_prompt(monkeypatch):
    monkeypatch.setattr(submit_hyp3, "save_job_state", lambda s: None)
    monkeypatch.setattr("builtins.input", lambda *_: "y")


@pytest.mark.parametrize("batch", [True, False])
def test_job_id_is_saved_for_batch_and_job_returns(batch):
    h = FakeHyP3(return_batch=batch)
    state = submit_hyp3.submit_jobs(h, [_g()], {})
    assert state == {SCENE + "-GRD_HD": "job-1"}
    assert h.submitted == [SCENE]  # scene name, not fileID


def test_jobs_already_on_account_are_not_paid_twice():
    h = FakeHyP3(existing=[_job("old-1")])
    state = submit_hyp3.submit_jobs(h, [_g()], {})
    assert h.submitted == []
    assert state == {SCENE + "-GRD_HD": "old-1"}


def test_failed_or_other_resolution_jobs_are_resubmitted():
    h = FakeHyP3(existing=[_job("bad", status="FAILED"), _job("30m", resolution=30)])
    submit_hyp3.submit_jobs(h, [_g()], {})
    assert h.submitted == [SCENE]


# --- download_with_resume: flaky Wi-Fi must resume, not restart or hang ---

import requests  # noqa: E402
from hyp3_sdk.exceptions import HyP3SDKError  # noqa: E402

PAYLOAD = bytes(range(256)) * 400  # 102,400 bytes


class FakeResp:
    def __init__(self, status, body, headers=None, drop_after=None):
        self.status_code, self._body, self.headers = status, body, headers or {}
        self._drop_after = drop_after

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.exceptions.HTTPError(str(self.status_code))

    def iter_content(self, chunk_size):
        sent = 0
        for k in range(0, len(self._body), 10_000):
            if self._drop_after is not None and sent >= self._drop_after:
                raise requests.exceptions.ChunkedEncodingError("connection dropped")
            block = self._body[k:k + 10_000]
            sent += len(block)
            yield block


class FakeServer:
    """Serves PAYLOAD; honours Range unless told not to; can drop the first transfer."""
    def __init__(self, drop_first_after=None, honour_range=True):
        self.drop, self.honour_range, self.requests = drop_first_after, honour_range, []

    def get(self, url, stream, timeout, headers):
        assert timeout and timeout[1] > 0          # never wait forever
        self.requests.append(dict(headers))
        start = int(headers["Range"].split("=")[1].rstrip("-")) if "Range" in headers else 0
        if start and not self.honour_range:
            start, status = 0, 200
        else:
            status = 206 if start else 200
        if start >= len(PAYLOAD):
            return FakeResp(416, b"")
        body = PAYLOAD[start:]
        drop, self.drop = self.drop, None
        return FakeResp(status, body, {"content-length": str(len(body))}, drop_after=drop)


def test_dropped_connection_resumes_where_it_stopped(tmp_path):
    srv, dest = FakeServer(drop_first_after=40_000), tmp_path / "a.zip"
    with pytest.raises(requests.exceptions.RequestException):
        submit_hyp3.download_with_resume("u", dest, session=srv, log=lambda *_: None)
    assert not dest.exists()                                   # half file never looks finished
    assert (tmp_path / "a.zip.part").stat().st_size == 40_000
    submit_hyp3.download_with_resume("u", dest, session=srv, log=lambda *_: None)
    assert srv.requests[-1] == {"Range": "bytes=40000-"}        # resumed, not restarted
    assert dest.read_bytes() == PAYLOAD and not (tmp_path / "a.zip.part").exists()


def test_server_ignoring_range_restarts_cleanly(tmp_path):
    srv, dest = FakeServer(drop_first_after=40_000, honour_range=False), tmp_path / "a.zip"
    with pytest.raises(requests.exceptions.RequestException):
        submit_hyp3.download_with_resume("u", dest, session=srv, log=lambda *_: None)
    submit_hyp3.download_with_resume("u", dest, session=srv, log=lambda *_: None)
    assert dest.read_bytes() == PAYLOAD                         # no duplicated bytes


def test_part_already_complete_is_just_renamed(tmp_path):
    (tmp_path / "a.zip.part").write_bytes(PAYLOAD)
    submit_hyp3.download_with_resume("u", tmp_path / "a.zip", session=FakeServer(), log=lambda *_: None)
    assert (tmp_path / "a.zip").read_bytes() == PAYLOAD


# --- poll_and_download: keep going through expiry, failures, low disk, Wi-Fi drops ---


class FakeJob:
    def __init__(self, job_id, statuses, expired=False):
        self.job_id, self._statuses, self._expired = job_id, list(statuses), expired
        self.files = [{"url": f"https://x/{job_id}.zip", "filename": f"{job_id}.zip"}]

    @property
    def status_code(self):
        return self._statuses[0]

    def advance(self):
        if len(self._statuses) > 1:
            self._statuses.pop(0)

    def expired(self):
        return self._expired


class PollHyP3:
    def __init__(self, jobs, status_outages=0):
        self.jobs, self.calls, self.outages = {j.job_id: j for j in jobs}, 0, status_outages

    def find_jobs(self, **kw):
        if self.outages:
            self.outages -= 1
            raise requests.exceptions.ConnectionError("Wi-Fi down")
        if self.calls:
            for j in self.jobs.values():
                j.advance()
        self.calls += 1
        return list(self.jobs.values())

    def get_job_by_id(self, jid):
        return self.jobs[jid]


@pytest.fixture
def no_crop(monkeypatch):
    shrunk = []
    monkeypatch.setattr(submit_hyp3.clip_rtc, "shrink_product_zip",
                        lambda path, out, aoi: shrunk.append(Path(path).name) or Path(path).unlink())
    monkeypatch.setattr(submit_hyp3.config, "load_crop_area", lambda: None)
    return shrunk


def _fake_download(fail_times=0):
    state = {"left": fail_times}

    def dl(url, dest):
        if state["left"]:
            state["left"] -= 1
            raise requests.exceptions.ConnectionError("Wi-Fi dropped")
        dest.write_bytes(b"zip")
        return dest
    return dl


def _run(hyp3, tmp_path, free=10**12, stage_free=10**12, download=None, workers=1, sleep=None):
    sleeps = []
    state = {f"g{jid}": jid for jid in hyp3.jobs}
    stage = tmp_path / "stage"
    submit_hyp3.poll_and_download(
        hyp3, state, out_dir=tmp_path, stage_dir=stage, workers=workers, poll_s=0, net_wait_s=0,
        free_bytes=lambda path: stage_free if Path(path) == stage else free,
        download=download or _fake_download(), sleep=sleep or sleeps.append)
    return sleeps


from pathlib import Path  # noqa: E402


def test_finished_jobs_download_while_others_still_run(tmp_path, no_crop):
    h = PollHyP3([FakeJob("a", ["SUCCEEDED"]), FakeJob("b", ["RUNNING", "RUNNING", "SUCCEEDED"])])
    _run(h, tmp_path)
    assert no_crop == ["a.zip", "b.zip"]          # a first, without waiting for b
    assert (tmp_path / "a.done").exists() and (tmp_path / "b.done").exists()


def test_expired_job_is_skipped_not_fatal(tmp_path, no_crop):
    h = PollHyP3([FakeJob("old", ["SUCCEEDED"], expired=True), FakeJob("ok", ["SUCCEEDED"])])
    _run(h, tmp_path)
    assert not (tmp_path / "old.done").exists() and (tmp_path / "ok.done").exists()


def test_failed_job_does_not_block_the_rest(tmp_path, no_crop):
    h = PollHyP3([FakeJob("bad", ["FAILED"]), FakeJob("ok", ["SUCCEEDED"])])
    _run(h, tmp_path)
    assert (tmp_path / "ok.done").exists()


def test_low_disk_stops_before_downloading(tmp_path, no_crop):
    h = PollHyP3([FakeJob("a", ["SUCCEEDED"])])
    _run(h, tmp_path, free=10**9)
    assert no_crop == [] and not (tmp_path / "a.done").exists()


def test_rerun_after_interrupt_skips_finished(tmp_path, no_crop):
    (tmp_path / "a.done").touch()                  # finished before Ctrl+C
    h = PollHyP3([FakeJob("a", ["SUCCEEDED"]), FakeJob("b", ["SUCCEEDED"])])
    _run(h, tmp_path)
    assert no_crop == ["b.zip"] and (tmp_path / "b.done").exists()


def test_wifi_drops_mid_run_then_everything_finishes(tmp_path, no_crop):
    h = PollHyP3([FakeJob("a", ["SUCCEEDED"]), FakeJob("b", ["SUCCEEDED"])])
    sleeps = _run(h, tmp_path, download=_fake_download(fail_times=3))
    assert (tmp_path / "a.done").exists() and (tmp_path / "b.done").exists()
    assert len(sleeps) >= 3                        # waited out each outage instead of crashing


def test_wifi_down_while_checking_status_is_waited_out(tmp_path, no_crop):
    h = PollHyP3([FakeJob("a", ["SUCCEEDED"])], status_outages=2)
    _run(h, tmp_path)
    assert (tmp_path / "a.done").exists()


def test_corrupt_zip_is_deleted_and_fetched_again(tmp_path, monkeypatch):
    import zipfile
    monkeypatch.setattr(submit_hyp3.config, "load_crop_area", lambda: None)
    calls = []

    def shrink(path, out, aoi):
        calls.append(path)
        if len(calls) == 1:
            raise zipfile.BadZipFile("truncated")
        Path(path).unlink()
    monkeypatch.setattr(submit_hyp3.clip_rtc, "shrink_product_zip", shrink)
    h = PollHyP3([FakeJob("a", ["SUCCEEDED"])])
    _run(h, tmp_path)
    assert len(calls) == 2 and (tmp_path / "a.done").exists()


def test_parallel_downloads_all_finish(tmp_path, no_crop):
    h = PollHyP3([FakeJob(c, ["SUCCEEDED"]) for c in "abcde"])
    _run(h, tmp_path, workers=3)
    assert sorted(no_crop) == [f"{c}.zip" for c in "abcde"]
    assert all((tmp_path / f"{c}.done").exists() for c in "abcde")


def test_zips_are_staged_on_laptop_and_only_crops_reach_usb(tmp_path, no_crop, monkeypatch):
    seen = []
    def dl(url, dest):
        seen.append(dest.parent.name)
        dest.write_bytes(b"zip")
        return dest
    _run(PollHyP3([FakeJob("a", ["SUCCEEDED"])]), tmp_path, download=dl)
    assert seen == ["stage"] and not list(tmp_path.glob("*.zip"))


def _concurrency_probe():
    import threading
    import time as _t
    state = {"now": 0, "max": 0}
    lock = threading.Lock()
    def dl(url, dest):
        with lock:
            state["now"] += 1
            state["max"] = max(state["max"], state["now"])
        _t.sleep(0.05)
        with lock:
            state["now"] -= 1
        dest.write_bytes(b"zip")
        return dest
    return dl, state


def test_staging_space_limits_parallelism(tmp_path, no_crop):
    dl, state = _concurrency_probe()
    # room for one 1.1 GB zip above the 1 GB reserve, not two
    _run(PollHyP3([FakeJob(c, ["SUCCEEDED"]) for c in "abc"]), tmp_path,
         stage_free=2_500_000_000, download=dl, workers=3)
    assert state["max"] == 1 and all((tmp_path / f"{c}.done").exists() for c in "abc")


def test_no_staging_room_stops_cleanly(tmp_path, no_crop):
    _run(PollHyP3([FakeJob("a", ["SUCCEEDED"])]), tmp_path, stage_free=1_500_000_000)
    assert no_crop == [] and not (tmp_path / "a.done").exists()


def test_stale_zip_from_old_run_on_usb_is_removed(tmp_path, no_crop):
    (tmp_path / "a.zip").write_bytes(b"half from the old downloader")
    _run(PollHyP3([FakeJob("a", ["SUCCEEDED"])]), tmp_path)
    assert not (tmp_path / "a.zip").exists() and (tmp_path / "a.done").exists()


def test_ctrl_c_propagates_and_stops(tmp_path, no_crop):
    def interrupt(_):
        raise KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        _run(PollHyP3([FakeJob("a", ["SUCCEEDED"])], status_outages=1), tmp_path, sleep=interrupt)


def test_stop_event_ends_download_and_keeps_part(tmp_path):
    import threading
    stop = threading.Event()
    stop.set()
    with pytest.raises(submit_hyp3.DownloadStopped):
        submit_hyp3.download_with_resume("u", tmp_path / "a.zip", session=FakeServer(),
                                         log=lambda *_: None, stop=stop)
    assert (tmp_path / "a.zip.part").exists() and not (tmp_path / "a.zip").exists()


def test_partial_files_already_on_disk_are_not_double_counted(tmp_path, no_crop):
    """3.0 GB free with 1.1 GB of a resumed zip already staged: the old check
    (2 x 1.1 + 1.0 = 3.2 GB) refused a second download; it fits."""
    stage = tmp_path / "stage"
    stage.mkdir()
    big = stage / "a.zip.part"
    with open(big, "wb") as f:
        f.truncate(1_100_000_000)               # sparse: no real disk used
    dl, state = _concurrency_probe()
    _run(PollHyP3([FakeJob(c, ["SUCCEEDED"]) for c in "ab"]), tmp_path,
         stage_free=3_000_000_000, download=dl, workers=3)
    assert state["max"] == 2


def test_resumed_download_reports_progress_in_clean_steps(tmp_path):
    srv, dest, lines = FakeServer(drop_first_after=70_000), tmp_path / "a.zip", []
    with pytest.raises(requests.exceptions.RequestException):
        submit_hyp3.download_with_resume("u", dest, session=srv, log=lambda *_: None)
    submit_hyp3.download_with_resume("u", dest, session=srv, log=lines.append)
    pct = [l.split("...")[1].split("%")[0].strip() for l in lines if "% of" in l]
    assert len(pct) == 2 and 75 <= int(pct[0]) < 100 and pct[1] == "100"  # resumed at 68%: no 25/50 or per-chunk spam


def test_staged_bytes_survives_files_vanishing(tmp_path, monkeypatch):
    (tmp_path / "a.zip").write_bytes(b"x" * 10)
    (tmp_path / "b.zip").write_bytes(b"y" * 5)
    real_stat = Path.stat
    def flaky_stat(self, *a, **k):
        if self.name == "b.zip":
            raise FileNotFoundError(self)     # deleted by a worker mid-listing
        return real_stat(self, *a, **k)
    monkeypatch.setattr(Path, "stat", flaky_stat)
    assert submit_hyp3._staged_bytes(tmp_path) == 10


def test_staging_guard_follows_resolution(tmp_path, no_crop, monkeypatch):
    """At 10 m a zip is ~4x bigger: 3 GB free must refuse to stage even one download."""
    monkeypatch.setattr(submit_hyp3.config, "HYP3_RESOLUTION", 10)
    _run(PollHyP3([FakeJob("a", ["SUCCEEDED"])]), tmp_path, stage_free=3_000_000_000)
    assert no_crop == [] and not (tmp_path / "a.done").exists()
    monkeypatch.setattr(submit_hyp3.config, "HYP3_RESOLUTION", 20)
    _run(PollHyP3([FakeJob("b", ["SUCCEEDED"])]), tmp_path, stage_free=3_000_000_000)
    assert (tmp_path / "b.done").exists()
