"""The resilience layer: the retry gate, the smoke test and rollback record,
the weekly snapshot restore, the expiry checks, and the attention items and
issue texts. Every network call goes to a fake session."""

import gzip
from pathlib import Path
import json
import logging
from datetime import date, datetime, timedelta, timezone
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

from awardwatch_pipeline import nightly, organizations, resilience
from awardwatch_pipeline.db import connect, log_run

TODAY = date(2026, 10, 22)
NOW = datetime(2026, 10, 22, 0, 50, tzinfo=timezone.utc)
VERSION_A = "0a1b2c3d-1111-4222-8333-444455556666"
VERSION_B = "9f8e7d6c-aaaa-4bbb-8ccc-ddddeeeeffff"
DEPLOY_TOKEN = "tok-deploy-secret-value"
ANALYTICS_TOKEN = "tok-analytics-secret-value"
ACCOUNT = "abc123abc123abc123abc123abc123ab"


class Resp:
    def __init__(self, status, text="", headers=None, json_data=None, chunks=None):
        self.status_code = status
        self.text = text
        self.headers = headers or {}
        self._json = json_data
        self._chunks = chunks or []
        self.closed = False

    def json(self):
        if self._json is None:
            raise ValueError("not JSON")
        return self._json

    def iter_content(self, size):
        yield from self._chunks

    def close(self):
        self.closed = True


class FakeHttp:
    """Answers by exact URL from a queue (the last answer repeats); an
    exception in the queue is raised. Records every call."""

    def __init__(self, routes):
        self.routes = {url: list(v) if isinstance(v, list) else [v] for url, v in routes.items()}
        self.calls = []

    def get(self, url, headers=None, timeout=None, stream=False, **kwargs):
        self.calls.append((url, dict(headers or {})))
        queue = self.routes.get(url)
        if queue is None:
            return Resp(404)
        answer = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    def close(self):
        pass


# -- gate ---------------------------------------------------------------------


# The day's clock for the gate (UTC): the main run's stages start about 12:45
# when the Worker dispatches it at 12:30, and it ends about 14:45.
STARTED = "2026-10-22T12:44:10Z"
ENDED = "2026-10-22T14:48:10+00:00"


def at(hhmm: str, day: str = "2026-10-22") -> datetime:
    return datetime.fromisoformat(f"{day}T{hhmm}:00+00:00")


def clean_status(**extra):
    status = {"run_at": ENDED, "run_started": STARTED, "ok": True, "stages": [],
              "steps": {"restore": "success", "pipeline": "success", "deploy": "success"}}
    status.update(extra)
    return status


def test_the_gate_skips_only_after_a_clean_deployed_run_that_started_today_from_noon():
    # GitHub's late 12:30 schedule, the 16:30 and 20:30 slots after a clean main run: skip.
    for now in ("13:30", "16:30", "20:30", "20:53", "23:59"):
        skip, reason = resilience.gate(clean_status(), at(now))
        assert skip and "started at 12:44 UTC and finished clean" in reason, now
    # After a main run that did not finish clean, or did not deploy: the slots run it again.
    assert resilience.gate(clean_status(ok=False), at("16:30"))[0] is False
    assert resilience.gate(clean_status(steps={"deploy": "failure"}), at("16:30"))[0] is False
    assert resilience.gate(clean_status(steps={"deploy": "skipped"}), at("20:30"))[0] is False
    # A status from before the steps were recorded cannot show a deploy.
    old = clean_status()
    del old["steps"]
    assert resilience.gate(old, at("16:30"))[0] is False
    # Yesterday's clean run is not today's: the day's first slot runs.
    assert resilience.gate(clean_status(), at("12:30", "2026-10-23"))[0] is False
    # The start is read in UTC whatever offset it was written with.
    assert resilience.gate(clean_status(run_started="2026-10-22T05:44:10-07:00"), at("16:30"))[0] is True
    assert resilience.gate(clean_status(run_started="2026-10-22T04:59:59-07:00"), at("16:30"))[0] is False


def test_nothing_runs_before_noon_utc_whatever_the_status_says():
    # A stray trigger after midnight UTC (GitHub's late 20:30 schedule of the day before, as at 01:56 on
    # 2026-11-19) or any gated trigger in the morning: skip, before the status is even read.
    for now in ("00:00", "01:56", "03:00", "11:59"):
        for status in (clean_status(), clean_status(ok=False), None, "{not json", {}):
            skip, reason = resilience.gate(status, at(now))
            assert skip and "before 12:00" in reason, (now, status)
    # Noon itself is the day's: a status from yesterday runs the refresh.
    assert resilience.gate(clean_status(run_started="2026-10-21T12:44:10Z", run_at="2026-10-21T14:48:10Z"),
                           at("12:00"))[0] is False
    # The clock is read in UTC whatever offset it carries: 04:30 in BC is 11:30 UTC.
    assert resilience.gate(clean_status(), datetime.fromisoformat("2026-10-22T04:30:00-07:00"))[0] is True
    assert resilience.gate(None, datetime(2026, 10, 22, 11, 30))[0] is True


def test_a_run_started_by_hand_in_the_night_is_not_the_day_s():
    # Started at 03:00 UTC by hand (gate "false", so its own gate never asked), ended at 05:15: the 12:30
    # slot still runs, so the night reads the morning's files.
    night = clean_status(run_started="2026-10-22T03:08:00Z", run_at="2026-10-22T05:15:00+00:00")
    skip, reason = resilience.gate(night, at("12:30"))
    assert skip is False and "started at 2026-10-22 03:08 UTC" in reason
    # Once the 12:30 run has finished clean, the later slots skip.
    assert resilience.gate(clean_status(), at("16:30"))[0] is True
    # A run that started at noon or later is the day's, wherever it started from.
    assert resilience.gate(clean_status(run_started="2026-10-22T12:00:00Z"), at("16:30"))[0] is True
    assert resilience.gate(clean_status(run_started="2026-10-22T11:59:59Z"), at("16:30"))[0] is False


def test_an_old_status_without_a_start_is_read_by_its_end():
    old = clean_status()
    del old["run_started"]
    assert resilience.gate(old, at("16:30")) == (True, f"today's run finished clean at {ENDED}; nothing to do")
    # The night run by hand ended before noon: not the day's.
    assert resilience.gate({**old, "run_at": "2026-10-22T05:15:00+00:00"}, at("12:30"))[0] is False
    # A run that ended just before midnight is yesterday's.
    assert resilience.gate({**old, "run_at": "2026-10-21T23:59:59Z"}, at("12:30"))[0] is False
    # A start that is there but does not read falls back to the end, as one that is missing.
    for odd in (None, "", "soon", 5):
        assert resilience.gate({**old, "run_started": odd}, at("16:30"))[0] is True, odd
        assert resilience.gate({**old, "run_started": odd, "run_at": "2026-10-22T05:15:00Z"}, at("16:30"))[0] is False


@pytest.mark.parametrize("raw", [None, [], "text", {"ok": True}, {"run_at": "soon", "ok": True}, {"run_at": 5},
                                 {"run_started": "soon", "run_at": None, "ok": True}])
def test_the_gate_runs_the_refresh_on_anything_unreadable(raw):
    assert resilience.gate(raw, at("16:30"))[0] is False


def test_gate_command_writes_its_output_and_never_fails(tmp_path, monkeypatch):
    gh = tmp_path / "gh_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(gh))
    status = tmp_path / "status.json"
    status.write_text(json.dumps(clean_status()))
    # The time as the workflow writes it, date -u +%Y-%m-%dT%H:%M:%SZ.
    assert nightly.main(["gate", "--status", str(status), "--now", "2026-10-22T16:31:05Z"]) == 0
    assert gh.read_text() == "skip=true\n"
    gh.unlink()
    # The download found nothing, or left a broken file: the refresh runs.
    assert nightly.main(["gate", "--status", str(tmp_path / "missing.json"), "--now", "2026-10-22T16:31:05Z"]) == 0
    status.write_text("{not json")
    assert nightly.main(["gate", "--status", str(status), "--now", "2026-10-22T16:31:05Z"]) == 0
    # A clock that does not read, a date alone (which would read as midnight) or a time without its zone:
    # the gate cannot decide, and the refresh runs.
    status.write_text(json.dumps(clean_status()))
    for odd in ("not a time", "2026-10-22", "2026-10-22T16:31:05", ""):
        assert nightly.main(["gate", "--status", str(status), "--now", odd]) == 0
    assert gh.read_text() == "skip=false\n" * 6
    # Before noon: skip, whatever the file holds.
    gh.unlink()
    assert nightly.main(["gate", "--status", str(tmp_path / "missing.json"), "--now", "2026-10-23T01:56:00Z"]) == 0
    assert gh.read_text() == "skip=true\n"
    # The old argument is gone: the workflow passes the time.
    with pytest.raises(SystemExit):
        nightly.main(["gate", "--status", str(status), "--today", "2026-10-22"])


def test_a_status_written_by_a_clean_run_lets_the_gate_skip(tmp_path):
    db = tmp_path / "awardwatch.sqlite"
    connect(db).close()
    ended = datetime(2026, 10, 22, 14, 48, tzinfo=timezone.utc)
    status = nightly.run_status(db, STARTED, {"problems": []},
                                {"restore": "success", "pipeline": "success", "deploy": "success"}, now=ended,
                                smoke={"verdict": "ok", "detail": "4 pages answered 200"})
    assert status["run_started"] == "2026-10-22T12:44:10+00:00"
    assert resilience.gate(status, at("16:30"))[0] is True
    rolled = nightly.run_status(db, STARTED, {"problems": []}, {"deploy": "success"}, now=ended,
                                smoke={"verdict": "broken", "detail": "/ answered 500 and 500"}, rollback="rolled back")
    assert resilience.gate(rolled, at("16:30"))[0] is False
    # The same clean status from a run started by hand at 03:00 is not the day's.
    night = nightly.run_status(db, "2026-10-22T03:08:00Z", {"problems": []},
                               {"restore": "success", "pipeline": "success", "deploy": "success"},
                               now=datetime(2026, 10, 22, 5, 15, tzinfo=timezone.utc),
                               smoke={"verdict": "ok", "detail": "4 pages answered 200"})
    assert night["ok"] is True and resilience.gate(night, at("12:30"))[0] is False


def test_the_status_s_start_reads_in_utc_and_is_null_without_one(tmp_path):
    db = tmp_path / "awardwatch.sqlite"
    connect(db).close()
    for raw, read in (("2026-10-22T12:44:10Z", "2026-10-22T12:44:10+00:00"),
                      ("2026-10-22T05:44:10-07:00", "2026-10-22T12:44:10+00:00"),
                      (None, None), ("", None), ("not a time", None)):
        assert nightly.run_status(db, raw, None, {}, now=NOW)["run_started"] == read, raw
    # Through the command, from the file the pipeline step writes.
    started = tmp_path / "run_started.txt"
    started.write_text("2026-10-22T12:44:10Z\n", encoding="utf-8")
    out = tmp_path / "status.json"
    assert nightly.main(["status", "--db", str(db), "--started-file", str(started), "--step", "deploy=success",
                         "--out", str(out)]) == 0
    assert json.loads(out.read_text(encoding="utf-8"))["run_started"] == "2026-10-22T12:44:10+00:00"
    assert nightly.main(["status", "--db", str(db), "--started-file", str(tmp_path / "none.txt"),
                         "--step", "deploy=success", "--out", str(out)]) == 0
    assert json.loads(out.read_text(encoding="utf-8"))["run_started"] is None


# -- the live version ---------------------------------------------------------


def test_the_live_version_is_the_one_carrying_the_traffic():
    status = {"id": "dep", "created_on": "2026-10-21T00:40:00Z",
              "versions": [{"version_id": VERSION_A, "percentage": 100}]}
    assert resilience.live_version(json.dumps(status)) == VERSION_A
    split = dict(status, versions=[{"version_id": VERSION_A, "percentage": 10}, {"version_id": VERSION_B, "percentage": 90}])
    assert resilience.live_version(json.dumps(split)) == VERSION_B
    # A notice printed before the JSON does not hide it.
    assert resilience.live_version("Proxy environment variables detected.\n" + json.dumps(status, indent=2)) == VERSION_A


def test_the_live_version_reads_the_list_shapes_too():
    versions = [
        {"id": VERSION_A, "number": 7, "metadata": {"created_on": "2026-10-21T00:40:00.123Z"}},
        {"id": VERSION_B, "number": 8, "metadata": {"created_on": "2026-10-22T00:41:00.456Z"}},
    ]
    assert resilience.live_version(json.dumps(versions)) == VERSION_B
    deployments = [
        {"created_on": "2026-10-22T00:41:00Z", "versions": [{"version_id": VERSION_B, "percentage": 100}]},
        {"created_on": "2026-10-21T00:40:00Z", "versions": [{"version_id": VERSION_A, "percentage": 100}]},
    ]
    assert resilience.live_version(json.dumps(deployments)) == VERSION_B


@pytest.mark.parametrize("text", ["", "not json", "[]", "{}", '{"versions": [{"version_id": "x; rm -rf /", "percentage": 100}]}',
                                  '[{"id": "abc", "metadata": {"created_on": "2026-10-22T00:00:00Z"}}]'])
def test_no_live_version_without_a_well_formed_id(text):
    assert resilience.live_version(text) is None


def test_live_version_command(tmp_path, monkeypatch):
    gh = tmp_path / "gh_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(gh))
    src = tmp_path / "before.json"
    src.write_text(json.dumps({"versions": [{"version_id": VERSION_A, "percentage": 100}]}))
    out = tmp_path / "version_before.txt"
    assert nightly.main(["live-version", "--file", str(src), "--out", str(out)]) == 0
    assert gh.read_text() == f"version_id={VERSION_A}\n"
    assert out.read_text().strip() == VERSION_A
    src.write_text("X [ERROR] Authentication error [code: 10000]")
    assert nightly.main(["live-version", "--file", str(src)]) == 1
    assert gh.read_text() == f"version_id={VERSION_A}\n"


# -- the commit a version was deployed from (the nightly's tests job) ---------

FIXTURES = Path(__file__).parent / "fixtures"
# `wrangler versions view <id> --json` of a version both deploys annotate, and
# `wrangler deployments status --json` of the deployment carrying it.
VERSION_VIEW = json.loads((FIXTURES / "wrangler_versions_view.json").read_text(encoding="utf-8"))
DEPLOYMENT_STATUS = (FIXTURES / "wrangler_deployments_status.json").read_text(encoding="utf-8")
SHIPPED = "5d41402abc4b2a76b9719d911017c592ae0c1e2f"


def annotated(**annotations):
    """The fixture's version with these annotations alone (message= is workers/message, and so on)."""
    return json.dumps({**VERSION_VIEW, "annotations": {f"workers/{k}": v for k, v in annotations.items()}})


def test_the_live_commit_is_the_one_the_version_names():
    assert resilience.live_commit(json.dumps(VERSION_VIEW)) == SHIPPED
    # The message alone, or a tag that is a whole commit, names it too.
    assert resilience.live_commit(annotated(message=f"commit {SHIPPED}")) == SHIPPED
    assert resilience.live_commit(annotated(tag=SHIPPED)) == SHIPPED
    # A notice Wrangler prints before its JSON does not hide it.
    assert resilience.live_commit("Proxy environment variables detected.\n" + json.dumps(VERSION_VIEW, indent=2)) == SHIPPED
    # The deployment that carries the version reads as the version it carries.
    assert resilience.live_version(DEPLOYMENT_STATUS) == VERSION_VIEW["id"]


@pytest.mark.parametrize("text", [
    # Today's live version: deployed before the deploys wrote a tag or a message.
    annotated(triggered_by="deployment"),
    # A tag alone cannot give 40 characters.
    annotated(tag=SHIPPED[:12], triggered_by="deployment"),
    # A message of any other form.
    annotated(message=SHIPPED),
    annotated(message=f"commit {SHIPPED[:12]}"),
    annotated(message=f"commit {SHIPPED.upper()}"),
    annotated(message=f"Commit {SHIPPED}"),
    annotated(message=f"commit {SHIPPED} and more"),
    annotated(message=f"commit {SHIPPED}\n"),
    annotated(message=f"commit {SHIPPED}; rm -rf /"),
    annotated(message="Nightly smoke test failed after the deploy"),
    # A tag that disagrees with the message, or is not text.
    annotated(message=f"commit {SHIPPED}", tag="0123456789ab"),
    annotated(message=f"commit {SHIPPED}", tag=""),
    annotated(message=f"commit {SHIPPED}", tag=12),
    # No annotations, or not an object of them.
    json.dumps({k: v for k, v in VERSION_VIEW.items() if k != "annotations"}),
    json.dumps({**VERSION_VIEW, "annotations": [f"commit {SHIPPED}"]}),
    # The deployment's own annotations describe the deployment, never the code.
    DEPLOYMENT_STATUS,
    "", "not json", "[]", "X [ERROR] Authentication error [code: 10000]",
])
def test_no_live_commit_unless_the_version_names_one_well_formed(text):
    assert resilience.live_commit(text) is None


def test_live_commit_command_prints_the_commit_alone(tmp_path, capsys):
    src = tmp_path / "version.json"
    src.write_text(json.dumps(VERSION_VIEW), encoding="utf-8")
    assert nightly.main(["live-commit", "--file", str(src)]) == 0
    assert capsys.readouterr().out == f"{SHIPPED}\n"
    for body in (annotated(triggered_by="deployment"), DEPLOYMENT_STATUS, "{not json"):
        src.write_text(body, encoding="utf-8")
        assert nightly.main(["live-commit", "--file", str(src)]) == 1
        assert capsys.readouterr().out == ""
    assert nightly.main(["live-commit", "--file", str(tmp_path / "missing.json")]) == 1
    assert capsys.readouterr().out == ""


# -- smoke test ---------------------------------------------------------------

BASE = "https://awardwatch.example"
DATA_DATE = "2026-10-22"
PATHS = ["/", "/overview", "/tenders", "/data", "/organizations/org-a000000005"]


def page(date_text=DATA_DATE, status=200, headers=None):
    return Resp(status, f"<html><body>Data as of {date_text}</body></html>", headers)


def site(**overrides):
    routes = {BASE + p: page() for p in PATHS}
    routes.update({BASE + p: v for p, v in overrides.items()})
    return FakeHttp(routes)


def run_smoke(http, data_date=DATA_DATE):
    waits = []
    result = resilience.smoke(http, BASE, data_date, PATHS, sleep=waits.append, settle=20)
    return result, waits


def test_a_healthy_site_is_ok_without_a_second_try():
    http = site()
    result, waits = run_smoke(http)
    assert (result["verdict"], waits) == ("ok", [20])
    assert [u for u, _ in http.calls] == [BASE + p for p in PATHS]
    assert all(h["User-Agent"].startswith("AwardWatch/") for _, h in http.calls)


def test_a_page_answering_5xx_twice_is_broken():
    http = site(**{"/tenders": [Resp(500, "Error 1101 Worker threw exception"), Resp(502, "bad gateway")]})
    result, waits = run_smoke(http)
    assert result["verdict"] == "broken"
    assert result["detail"] == "/tenders answered 500 and 502"
    # The second try waits 30 seconds and asks again only for the page that failed.
    assert waits == [20, 30]
    assert [u for u, _ in http.calls].count(BASE + "/tenders") == 2 and len(http.calls) == len(PATHS) + 1


def test_a_5xx_that_recovers_is_ok():
    http = site(**{"/": [Resp(503, "busy"), page()]})
    result, _ = run_smoke(http)
    assert result["verdict"] == "ok"


@pytest.mark.parametrize("answer", [
    Resp(403, "<title>Attention Required! | Cloudflare</title>"),
    Resp(403, "forbidden"),
    # Under Attack Mode answers 503 with a challenge page: the edge, not the Worker.
    Resp(503, "<title>Just a moment...</title><script src='/cdn-cgi/challenge-platform/x'></script>"),
    Resp(503, "", headers={"cf-mitigated": "challenge"}),
])
def test_the_edge_refusing_the_runner_is_unverifiable_never_broken(answer):
    http = FakeHttp({BASE + p: answer for p in PATHS})
    result, _ = run_smoke(http)
    assert result["verdict"] == "unverifiable"
    assert "from the edge" in result["detail"]


# The part of the script Bot Fight Mode's JavaScript Detections put into every page of the live site that names the
# script (2026-12-04; the iframe and origin code left out, the ray shortened), and the parts of the zone's managed
# challenge page the detector reads (the same day).
DETECTIONS = ("<script>(function(){function c(){var b=a.contentDocument||(a.contentWindow&&a.contentWindow.document);"
              "if(b){var d=b.createElement('script');d.innerHTML=\"window.__CF$cv$params={r:'a64901c6',t:'MTc5'};"
              "var u='/cdn-cgi/challenge-platform/scripts/jsd/main.js?ray=a64901c6',a=document.createElement('script');"
              "a.src=u;document.getElementsByTagName('head')[0].appendChild(a);\";"
              "b.getElementsByTagName('head')[0].appendChild(d)}}})();</script>")
CHALLENGE_PATH = "/cdn-cgi/challenge-platform/h/g/orchestrate/chl_page/v1"
CHALLENGE_PAGE = ("<!DOCTYPE html><html lang=\"en-US\"><head><title>Just a moment...</title></head><body><script>"
                  "(function(){window._cf_chl_opt = {cFPWv: 'g',cType: 'managed'};var a = document.createElement('script');"
                  f"a.src = '{CHALLENGE_PATH}?ray=a64901c6';"
                  "document.getElementsByTagName('head')[0].appendChild(a);}());</script></body></html>")


def short_page(status=200, script=DETECTIONS):
    """A page short enough to put the script inside the 20,000 characters the detector reads."""
    return Resp(status, f"<html><body>Data as of {DATA_DATE}{script}</body></html>")


def test_a_page_carrying_the_detections_script_is_not_a_challenge():
    short = short_page()
    assert resilience._challenge(short, short.text) is False
    result, waits = run_smoke(site(**{p: short for p in PATHS}))
    assert (result["verdict"], waits) == ("ok", [20])
    # Any script under /cdn-cgi/challenge-platform/h/ that is not a challenge's orchestrate script is no marker.
    other = short_page(script="<script src='/cdn-cgi/challenge-platform/h/b/scripts/jsd/62ec4f06/main.js'></script>")
    assert resilience._challenge(other, other.text) is False


def test_a_5xx_carrying_the_detections_script_is_still_broken():
    # The harm a marker matching the script would do: the Worker's 5xx read as the edge, which never rolls back.
    result, _ = run_smoke(site(**{"/tenders": [short_page(500), short_page(500)]}))
    assert result["verdict"] == "broken"
    assert result["detail"] == "/tenders answered 500 and 500"


def test_the_zones_challenge_page_is_still_a_challenge():
    assert resilience._challenge(Resp(403, CHALLENGE_PAGE), CHALLENGE_PAGE) is True
    # Without its title, either remaining marker still tells it from a page carrying the detections script.
    untitled = CHALLENGE_PAGE.replace("Just a moment...", "")
    for kept, gone in (("_cf_chl_opt", CHALLENGE_PATH), (CHALLENGE_PATH, "_cf_chl_opt")):
        bare = untitled.replace(gone, "")
        assert kept in bare and resilience._challenge(Resp(403, bare), bare) is True
    # With all three gone the markers find nothing (a 403 alone still reads as the edge in judge_answer).
    stripped = untitled.replace("_cf_chl_opt", "").replace(CHALLENGE_PATH, "")
    assert resilience._challenge(Resp(403, stripped), stripped) is False
    # Under Attack Mode answers 503, which only the markers tell from the Worker's own 5xx.
    result, _ = run_smoke(FakeHttp({BASE + p: Resp(503, untitled) for p in PATHS}))
    assert result["verdict"] == "unverifiable" and "from the edge" in result["detail"]


def test_a_missing_data_date_or_a_strange_answer_is_unverifiable():
    stale, _ = run_smoke(site(**{"/data": page("2026-10-21")}))
    assert stale["verdict"] == "unverifiable" and "/data: 200 without the data date 2026-10-22" in stale["detail"]
    lost, _ = run_smoke(site(**{"/organizations/org-a000000005": Resp(404, "not found")}))
    assert lost["verdict"] == "unverifiable" and "404" in lost["detail"]
    down, _ = run_smoke(site(**{"/": ConnectionError("no route to host")}))
    assert down["verdict"] == "unverifiable" and "no answer (ConnectionError)" in down["detail"]
    # Without a date to look for, the dated pages cannot be confirmed.
    undated, _ = run_smoke(site(), data_date=None)
    assert undated["verdict"] == "unverifiable"
    # One 5xx and one timeout is not twice 5xx.
    mixed, _ = run_smoke(site(**{"/tenders": [Resp(500), TimeoutError("slow")]}))
    assert mixed["verdict"] == "unverifiable"


CHECK_KEY = "0123456789abcdef" * 4
# The key goes only to the site's own host over https (resilience.CHECK_HOSTS).
SITE = "https://awardwatch.ca"


class RecordingHttp(FakeHttp):
    """FakeHttp that also keeps each call's keyword arguments (allow_redirects)."""

    def __init__(self, routes):
        super().__init__(routes)
        self.kwargs = []

    def get(self, url, headers=None, timeout=None, stream=False, **kwargs):
        self.kwargs.append(kwargs)
        return super().get(url, headers=headers, timeout=timeout, stream=stream, **kwargs)


def site_at(base, **overrides):
    routes = {base + p: page() for p in PATHS}
    routes.update({base + p: v for p, v in overrides.items()})
    return RecordingHttp(routes)


def test_the_check_key_goes_with_every_request_and_never_into_the_result():
    """The zone's rule challenges a client that is not a verified crawler on the data pages; the smoke test's header
    with the key is how the runner gets past it from any network (2026-11-26: three pages answered from the edge)."""
    http = site_at(SITE, **{"/tenders": [Resp(403, "<title>Just a moment...</title>"), page()]})
    waits = []
    result = resilience.smoke(http, SITE, DATA_DATE, PATHS, sleep=waits.append, settle=20, key=CHECK_KEY)
    assert result["verdict"] == "ok" and result["keyed"] is True
    # Every request carries it, the second try included, beside the user agent, and follows no redirect.
    assert len(http.calls) == len(PATHS) + 1
    assert all(h[resilience.CHECK_HEADER] == CHECK_KEY and h["User-Agent"].startswith("AwardWatch/") for _, h in http.calls)
    assert all(kw.get("allow_redirects") is False for kw in http.kwargs)
    assert CHECK_KEY not in json.dumps(result)
    # A redirect is judged as it stands (not followed): unverifiable, never broken.
    moved = site_at(SITE, **{"/data": Resp(301, "", headers={"Location": "https://elsewhere.example/data"})})
    result = resilience.smoke(moved, SITE, DATA_DATE, PATHS, sleep=waits.append, settle=0, key=CHECK_KEY)
    assert result["verdict"] == "unverifiable" and "301" in result["detail"]
    assert [u for u, _ in moved.calls if "elsewhere" in u] == []
    # Without a key, no header at all, redirects followed as before, and the result says so.
    plain = site_at(SITE)
    result = resilience.smoke(plain, SITE, DATA_DATE, PATHS, sleep=waits.append, settle=0)
    assert result["keyed"] is False and not any(resilience.CHECK_HEADER in h for _, h in plain.calls)
    assert all("allow_redirects" not in kw for kw in plain.kwargs)


@pytest.mark.parametrize("base", [BASE, "http://awardwatch.ca", "https://www.awardwatch.ca", "https://awardwatch.ca:8443",
                                  "https://awardwatch.ca.example", "https://evil.example/awardwatch.ca"])
def test_the_check_key_goes_to_no_other_host_or_scheme(base):
    http = site_at(base)
    result = resilience.smoke(http, base, DATA_DATE, PATHS, sleep=lambda s: None, settle=0, key=CHECK_KEY)
    assert result["keyed"] is False
    assert not any(resilience.CHECK_HEADER in h for _, h in http.calls) and all("allow_redirects" not in kw for kw in http.kwargs)
    assert resilience.keyed_url(SITE + "/overview") and resilience.keyed_url(SITE + "/")


def test_the_check_key_is_read_only_when_well_formed():
    name = resilience.CHECK_KEY_ENV
    assert resilience.check_key({name: CHECK_KEY}) == CHECK_KEY
    assert resilience.check_key({name: f"  {CHECK_KEY}\n"}) == CHECK_KEY
    for bad in ("", "   ", CHECK_KEY.upper(), CHECK_KEY[:-1], CHECK_KEY + "0", CHECK_KEY[:-1] + "g", "x" * 64,
                f"{CHECK_KEY[:32]} {CHECK_KEY[32:]}"):
        assert resilience.check_key({name: bad}) is None, bad
    assert resilience.check_key({}) is None


def test_the_smoke_command_sends_the_key_from_its_environment_and_never_logs_or_writes_it(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "gh_output"))
    stats = tmp_path / "stats.json"
    stats.write_text(json.dumps({"data_as_of": DATA_DATE, "top_organizations_year": [{"id": "org-a000000005"}]}))
    out = tmp_path / "smoke.json"
    http = site_at(SITE)
    monkeypatch.setattr(nightly, "_session", lambda: http)
    monkeypatch.setenv(resilience.CHECK_KEY_ENV, CHECK_KEY)
    assert nightly.main(["smoke", "--base-url", SITE, "--stats", str(stats), "--out", str(out), "--settle", "0"]) == 0
    assert all(h.get(resilience.CHECK_HEADER) == CHECK_KEY for _, h in http.calls) and len(http.calls) == len(PATHS)
    written = out.read_text(encoding="utf-8")
    assert json.loads(written)["keyed"] is True and CHECK_KEY not in written
    assert CHECK_KEY not in caplog.text and "check key sent" in caplog.text

    def run(base: str) -> RecordingHttp:
        h = site_at(base)
        monkeypatch.setattr(nightly, "_session", lambda: h)
        assert nightly.main(["smoke", "--base-url", base, "--stats", str(stats), "--out", str(out), "--settle", "0"]) == 0
        assert not any(resilience.CHECK_HEADER in hd for _, hd in h.calls)
        return h

    # Another host gets no header, and the log says why.
    run(BASE)
    assert "check key not sent (not the site's own https host)" in caplog.text
    # A malformed secret sends nothing and says so; an unset one (an empty env line) likewise.
    monkeypatch.setenv(resilience.CHECK_KEY_ENV, CHECK_KEY[:-1])
    run(SITE)
    assert "check key not sent (not well formed)" in caplog.text and CHECK_KEY[:-1] not in caplog.text
    monkeypatch.setenv(resilience.CHECK_KEY_ENV, "")
    run(SITE)
    assert "check key not set" in caplog.text


def test_an_unconfirmed_smoke_test_is_a_notice_and_never_an_item_or_a_rollback(tmp_path):
    db = tmp_path / "awardwatch.sqlite"
    connect(db).close()
    ended = datetime(2026, 10, 22, 14, 48, tzinfo=timezone.utc)
    ran = {"restore": "success", "pipeline": "success", "deploy": "success"}
    edge = nightly.run_status(db, STARTED, {"problems": []}, ran, now=ended,
                              smoke={"verdict": "unverifiable", "detail": "/tenders: 403 from the edge"})
    assert edge["ok"] is True and edge["rollback"] == "not needed"
    assert {"source": "smoke", "detail": nightly.SMOKE_NOTICE} in edge["notices"]
    assert resilience.attention_items(edge) == []
    for dash in (chr(0x2014), chr(0x2013)):
        assert dash not in nightly.SMOKE_NOTICE
    clean = nightly.run_status(db, STARTED, {"problems": []}, ran, now=ended,
                               smoke={"verdict": "ok", "detail": "5 pages answered 200"})
    assert not any(n["source"] == "smoke" for n in clean["notices"])


def test_smoke_paths_take_one_well_formed_organization_from_stats():
    stats = {"top_organizations_year": [{"id": "../../admin"}, {"id": "org-A000000005"}, {"id": "org-a000000005"},
                                        {"id": "org-b"}]}
    assert resilience.smoke_paths(stats) == ["/", "/overview", "/tenders", "/data", "/organizations/org-a000000005"]
    assert resilience.smoke_paths(None) == ["/", "/overview", "/tenders", "/data"]
    assert resilience.smoke_paths({"top_organizations_year": "x"}) == ["/", "/overview", "/tenders", "/data"]
    assert resilience.smoke_paths({"top_organizations_year": []}) == ["/", "/overview", "/tenders", "/data"]


def test_smoke_command_writes_the_verdict(tmp_path, monkeypatch):
    gh = tmp_path / "gh_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(gh))
    stats = tmp_path / "stats.json"
    stats.write_text(json.dumps({"data_as_of": DATA_DATE, "top_organizations_year": [{"id": "org-a000000005"}]}))
    http = site(**{"/data": [Resp(500), Resp(500)]})
    monkeypatch.setattr(nightly, "_session", lambda: http)
    monkeypatch.setattr(resilience.time, "sleep", lambda s: None)
    out = tmp_path / "smoke.json"
    assert nightly.main(["smoke", "--base-url", BASE, "--stats", str(stats), "--out", str(out), "--settle", "0"]) == 1
    assert gh.read_text() == "verdict=broken\n"
    written = json.loads(out.read_text())
    assert written["verdict"] == "broken" and written["data_date"] == DATA_DATE and len(written["pages"]) == len(PATHS)
    http2 = site()
    monkeypatch.setattr(nightly, "_session", lambda: http2)
    assert nightly.main(["smoke", "--base-url", BASE, "--data-date", DATA_DATE, "--stats", str(stats),
                         "--out", str(out), "--settle", "0"]) == 0
    assert gh.read_text().endswith("verdict=ok\n")


# -- weekly snapshot restore --------------------------------------------------

OBJECTS = f"/client/v4/accounts/{ACCOUNT}/r2/buckets/awardwatch-data/objects"
MISSING = 'Downloading "awardwatch.sqlite.gz"\n[ERROR] The specified key does not exist.\n'


class FakeR2:
    """The bucket's listing and object downloads, as the REST API serves them."""

    def __init__(self, objects, list_answer=None, page_size=None):
        self.objects = objects  # key -> (bytes, last_modified)
        self.list_answer = list_answer
        self.page_size = page_size
        self.calls = []

    def get(self, url, headers=None, timeout=None, stream=False, **kwargs):
        self.calls.append((url, dict(headers or {})))
        parts = urlsplit(url)
        assert parts.scheme == "https" and parts.netloc == "api.cloudflare.com"
        if parts.path == OBJECTS:
            if self.list_answer is not None:
                return self.list_answer
            query = parse_qs(parts.query)
            prefix = query["prefix"][0]
            keys = sorted(k for k in self.objects if k.startswith(prefix))
            start = int(query.get("cursor", ["0"])[0])
            size = self.page_size or len(keys) or 1
            chunk = keys[start:start + size]
            more = start + size < len(keys)
            return Resp(200, json_data={
                "success": True, "errors": [],
                "result": [{"key": k, "last_modified": self.objects[k][1], "size": len(self.objects[k][0])} for k in chunk],
                "result_info": {"is_truncated": more, "cursor": str(start + size) if more else ""},
            })
        if parts.path.startswith(OBJECTS + "/"):
            key = unquote(parts.path[len(OBJECTS) + 1:])
            if key not in self.objects:
                return Resp(404, json_data={"success": False, "errors": [{"code": 10007, "message": "object not found"}]})
            body = self.objects[key][0]
            return Resp(200, chunks=[body[: len(body) // 2], body[len(body) // 2:]])
        return Resp(404)


def make_db(path, organizations_n=3):
    conn = connect(path)
    for i in range(organizations_n):
        organizations.upsert(conn, f"Supplier {i} Ltd", source="awards", province="BC", now="2026-10-18T00:00:00Z")
    conn.commit()
    conn.close()


def download(folder, key, *, body=None, exit_code=0, log=""):
    folder.mkdir(parents=True, exist_ok=True)
    if body is not None:
        (folder / key).write_bytes(body)
    (folder / f"{key}.exit").write_text(str(exit_code), encoding="utf-8")
    (folder / f"{key}.log").write_text(log, encoding="utf-8")


def snapshot_bytes(tmp_path, n):
    src = tmp_path / f"src-{n}.sqlite"
    make_db(src, n)
    return gzip.compress(src.read_bytes())


def r2(fake):
    return resilience.R2Rest(fake, ACCOUNT, DEPLOY_TOKEN, "awardwatch-data")


def both_missing(folder):
    download(folder, nightly.BACKUP, exit_code=1, log=MISSING)
    download(folder, nightly.PREVIOUS, exit_code=1, log=MISSING)


def test_both_nightly_backups_missing_restores_the_newest_weekly_snapshot(tmp_path):
    folder = tmp_path / "restore"
    both_missing(folder)
    fake = FakeR2({
        "backups/weekly/db-slot-3.sqlite.gz": (snapshot_bytes(tmp_path, 4), "2026-10-11T00:52:10.120Z"),
        "backups/weekly/db-slot-4.sqlite.gz": (snapshot_bytes(tmp_path, 5), "2026-10-18T00:51:30.500Z"),
        "backups/weekly/d1-slot-4.sql.gz": (b"x", "2026-10-19T00:00:00Z"),
        # Under the prefix but not a snapshot the save step writes.
        "backups/weekly/db-slot-4.sqlite.gz.old": (b"x", "2026-10-20T00:00:00Z"),
    }, page_size=1)
    ok, record = nightly.restore_record(folder, tmp_path / "awardwatch.sqlite", r2(fake))
    assert ok and record["source"] == "weekly"
    assert record["weekly_key"] == "backups/weekly/db-slot-4.sqlite.gz"
    assert record["weekly_uploaded"] == "2026-10-18T00:51:30+00:00"
    assert record["counts"]["organizations"] == 5
    # The listing followed its cursor, and every call carried the token in the header only.
    assert sum(1 for u, _ in fake.calls if urlsplit(u).path == OBJECTS) == 3
    assert all(h["Authorization"] == f"Bearer {DEPLOY_TOKEN}" and DEPLOY_TOKEN not in u for u, h in fake.calls)


def weekly_set(tmp_path, slot, n, uploaded, part_bytes=700):
    """The objects of a weekly snapshot saved in parts: each part, then the manifest (its time is the set's)."""
    gz = snapshot_bytes(tmp_path, n)
    work = tmp_path / f"set-{slot}"
    work.mkdir()
    (work / "whole.gz").write_bytes(gz)
    base = f"db-slot-{slot}.sqlite.gz"
    names = nightly.split_parts(work / "whole.gz", work, base, part_bytes)
    objects = {f"backups/weekly/{name}": ((work / name).read_bytes(), uploaded) for name in names}
    objects[f"backups/weekly/{base}.parts"] = ((work / f"{base}.parts").read_bytes(), uploaded)
    return objects, names


def test_a_weekly_snapshot_in_parts_is_found_by_its_manifest_and_joined(tmp_path):
    folder = tmp_path / "restore"
    both_missing(folder)
    objects, names = weekly_set(tmp_path, 5, 6, "2026-10-25T00:51:30Z")
    assert len(names) >= 2
    objects["backups/weekly/db-slot-4.sqlite.gz"] = (snapshot_bytes(tmp_path, 4), "2026-10-18T00:51:30Z")
    fake = FakeR2(objects)
    ok, record = nightly.restore_record(folder, tmp_path / "awardwatch.sqlite", r2(fake))
    assert ok and record["source"] == "weekly" and record["counts"]["organizations"] == 6
    assert record["weekly_key"] == "backups/weekly/db-slot-5.sqlite.gz.parts"
    downloaded = [unquote(urlsplit(u).path[len(OBJECTS) + 1:]) for u, _ in fake.calls if urlsplit(u).path != OBJECTS]
    assert downloaded == ["backups/weekly/db-slot-5.sqlite.gz.parts", *(f"backups/weekly/{n}" for n in names)]


def test_a_weekly_set_with_a_damaged_part_stops_the_run(tmp_path):
    folder = tmp_path / "restore"
    both_missing(folder)
    objects, names = weekly_set(tmp_path, 5, 6, "2026-10-25T00:51:30Z")
    body, when = objects[f"backups/weekly/{names[0]}"]
    objects[f"backups/weekly/{names[0]}"] = (b"x" + body[1:], when)
    ok, record = nightly.restore_record(folder, tmp_path / "awardwatch.sqlite", r2(FakeR2(objects)))
    assert not ok and f"{names[0]} does not match its manifest" in record["message"]
    assert not (tmp_path / "awardwatch.sqlite").exists()
    # A part the manifest lists but the bucket lacks: R2 answers 404, so the set is not whole.
    (tmp_path / "again").mkdir()
    objects, names = weekly_set(tmp_path / "again", 6, 6, "2026-10-25T00:51:30Z")
    del objects[f"backups/weekly/{names[-1]}"]
    ok, record = nightly.restore_record(folder, tmp_path / "awardwatch.sqlite", r2(FakeR2(objects)))
    assert not ok and "404" in record["message"]


def test_both_nightly_backups_damaged_restores_the_weekly_snapshot(tmp_path):
    folder = tmp_path / "restore"
    download(folder, nightly.BACKUP, body=b"\x1f\x8b broken")
    download(folder, nightly.PREVIOUS, body=b"<html>oops</html>")
    fake = FakeR2({"backups/weekly/db-slot-4.sqlite.gz": (snapshot_bytes(tmp_path, 3), "2026-10-18T00:51:30Z")})
    ok, source, message, counts = nightly.restore(folder, tmp_path / "awardwatch.sqlite", r2(fake))
    assert (ok, source, counts["organizations"]) == (True, "weekly", 3)
    assert "awardwatch.sqlite.gz: not a complete gzip file" in message


def test_a_nightly_backup_that_could_not_be_downloaded_never_falls_back_to_a_weekly_one(tmp_path):
    folder = tmp_path / "restore"
    download(folder, nightly.BACKUP, exit_code=1, log="[ERROR] A request to the Cloudflare API failed. (503)")
    download(folder, nightly.PREVIOUS, exit_code=1, log=MISSING)
    fake = FakeR2({"backups/weekly/db-slot-4.sqlite.gz": (snapshot_bytes(tmp_path, 3), "2026-10-18T00:51:30Z")})
    ok, record = nightly.restore_record(folder, tmp_path / "awardwatch.sqlite", r2(fake))
    assert not ok and "503" in record["message"]
    assert fake.calls == []


def test_a_good_nightly_backup_never_asks_for_the_weekly_ones(tmp_path):
    folder = tmp_path / "restore"
    src = tmp_path / "src.sqlite"
    make_db(src)
    download(folder, nightly.BACKUP, body=gzip.compress(src.read_bytes()))
    download(folder, nightly.PREVIOUS, exit_code=1, log=MISSING)
    fake = FakeR2({})
    ok, record = nightly.restore_record(folder, tmp_path / "awardwatch.sqlite", r2(fake))
    assert ok and record["source"] == "backup" and fake.calls == []


def test_nothing_anywhere_is_still_a_first_run(tmp_path):
    folder = tmp_path / "restore"
    both_missing(folder)
    fake = FakeR2({"backups/weekly/d1-latest.sql.gz": (b"x", "2026-10-18T00:51:30Z")})
    ok, record = nightly.restore_record(folder, tmp_path / "awardwatch.sqlite", r2(fake))
    assert ok and record["source"] == "none" and "first run" in record["message"]
    assert not (tmp_path / "awardwatch.sqlite").exists()


def test_damaged_nightly_backups_and_no_snapshot_stop_the_run(tmp_path):
    folder = tmp_path / "restore"
    download(folder, nightly.BACKUP, body=b"\x1f\x8b broken")
    download(folder, nightly.PREVIOUS, exit_code=1, log=MISSING)
    ok, record = nightly.restore_record(folder, tmp_path / "awardwatch.sqlite", r2(FakeR2({})))
    assert not ok and "weekly snapshots: none in R2" in record["message"]


def test_a_listing_that_fails_stops_the_run_and_names_no_token(tmp_path):
    folder = tmp_path / "restore"
    both_missing(folder)
    refusal = Resp(403, json_data={"success": False, "errors": [{"code": 10000, "message": f"Authentication error {DEPLOY_TOKEN}"}]})
    ok, record = nightly.restore_record(folder, tmp_path / "awardwatch.sqlite", r2(FakeR2({}, list_answer=refusal)))
    assert not ok and record["source"] == "none"
    assert "weekly snapshots: the listing answered HTTP 403 (10000 Authentication error [token])" in record["message"]
    assert DEPLOY_TOKEN not in json.dumps(record)


def test_a_listing_of_an_unexpected_shape_never_reads_as_a_first_run(tmp_path):
    folder = tmp_path / "restore"
    both_missing(folder)
    undated = Resp(200, json_data={"success": True, "result": [{"key": "backups/weekly/db-slot-4.sqlite.gz", "size": 9}],
                                   "result_info": {"is_truncated": False}})
    ok, record = nightly.restore_record(folder, tmp_path / "awardwatch.sqlite", r2(FakeR2({}, list_answer=undated)))
    assert not ok and "without an upload time" in record["message"]
    for odd in ({"success": True, "result": {"buckets": []}}, {"success": False, "result": []}, None):
        answer = Resp(200, json_data=odd) if odd is not None else Resp(200, "<html>")
        ok, record = nightly.restore_record(folder, tmp_path / "awardwatch.sqlite", r2(FakeR2({}, list_answer=answer)))
        assert not ok and "weekly snapshots: the listing answered without" in record["message"]


def test_a_damaged_weekly_snapshot_stops_the_run(tmp_path):
    folder = tmp_path / "restore"
    both_missing(folder)
    fake = FakeR2({"backups/weekly/db-slot-4.sqlite.gz": (gzip.compress(b"not sqlite" * 500), "2026-10-18T00:51:30Z")})
    ok, record = nightly.restore_record(folder, tmp_path / "awardwatch.sqlite", r2(fake))
    assert not ok and "backups/weekly/db-slot-4.sqlite.gz:" in record["message"]
    assert not (tmp_path / "awardwatch.sqlite").exists()


def test_restore_command_reads_the_weekly_snapshots_with_the_runs_token(tmp_path, monkeypatch, caplog):
    folder = tmp_path / "restore"
    both_missing(folder)
    fake = FakeR2({"backups/weekly/db-slot-4.sqlite.gz": (snapshot_bytes(tmp_path, 3), "2026-10-18T00:51:30Z")})
    monkeypatch.setattr(nightly, "_session", lambda: fake)
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", DEPLOY_TOKEN)
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", ACCOUNT)
    out = tmp_path / "restore.json"
    with caplog.at_level(logging.INFO):
        assert nightly.main(["restore", "--dir", str(folder), "--db", str(tmp_path / "awardwatch.sqlite"), "--out", str(out),
                             "--bucket", "awardwatch-data"]) == 0
    record = json.loads(out.read_text())
    assert (record["source"], record["weekly_uploaded"]) == ("weekly", "2026-10-18T00:51:30+00:00")
    assert DEPLOY_TOKEN not in caplog.text and DEPLOY_TOKEN not in out.read_text()
    # Without the token (a dev machine) the decision is the one from before.
    monkeypatch.delenv("CLOUDFLARE_API_TOKEN")
    (tmp_path / "awardwatch.sqlite").unlink()
    assert nightly.main(["restore", "--dir", str(folder), "--db", str(tmp_path / "awardwatch.sqlite"), "--out", str(out)]) == 0
    assert json.loads(out.read_text())["source"] == "none"


# -- expiry checks ------------------------------------------------------------

VERIFY_USER = f"{resilience.API}/user/tokens/verify"
VERIFY_ACCOUNT = f"{resilience.API}/accounts/{ACCOUNT}/tokens/verify"
REGISTRAR = f"{resilience.API}/accounts/{ACCOUNT}/registrar/domains/awardwatch.ca"
FIRST = date(2026, 11, 1)
FIRST_NOW = datetime(2026, 11, 1, 0, 55, tzinfo=timezone.utc)


class TokenApi(FakeHttp):
    """Answers each token by its Authorization header."""

    def __init__(self, by_token):
        super().__init__({})
        self.by_token = by_token

    def get(self, url, headers=None, timeout=None, stream=False, **kwargs):
        self.calls.append((url, dict(headers or {})))
        token = (headers or {}).get("Authorization", "").removeprefix("Bearer ")
        answer = self.by_token.get((token, url), Resp(404))
        if isinstance(answer, Exception):
            raise answer
        return answer


def verified(status="active", expires=None):
    result = {"id": "t1", "status": status}
    if expires:
        result["expires_on"] = expires
    return Resp(200, json_data={"success": True, "result": result, "errors": []})


def refused(code=10000, message="Authentication error", status=403):
    return Resp(status, json_data={"success": False, "errors": [{"code": code, "message": message}]})


ENV = {"CLOUDFLARE_API_TOKEN": DEPLOY_TOKEN, "CLOUDFLARE_ANALYTICS_TOKEN": ANALYTICS_TOKEN, "CLOUDFLARE_ACCOUNT_ID": ACCOUNT}


def test_checks_run_on_the_first_day_of_a_month_only():
    assert resilience.checks_due(FIRST) and not resilience.checks_due(TODAY)
    # No request at all on another day.
    assert resilience.run_checks(TODAY, ENV, None, domain="awardwatch.ca") == {"due": False, "date": "2026-10-22", "items": []}


def test_tokens_and_domain_far_from_expiry_are_ok_and_a_missing_permission_is_unknown():
    api = TokenApi({
        (DEPLOY_TOKEN, VERIFY_USER): verified(expires="2027-06-01T00:00:00Z"),
        (ANALYTICS_TOKEN, VERIFY_USER): verified(),
        (DEPLOY_TOKEN, REGISTRAR): refused(),
    })
    result = resilience.run_checks(FIRST, ENV, api, domain="awardwatch.ca", now=FIRST_NOW)
    assert result["deploy_token"] == {"status": "active", "expires_on": "2027-06-01T00:00:00+00:00", "days_left": 211, "state": "ok"}
    assert result["analytics_token"] == {"status": "active", "expires_on": None, "state": "ok"}
    assert result["domain"]["state"] == "unknown" and "lacks the permission" in result["domain"]["detail"]
    assert result["items"] == []


def test_a_token_or_domain_close_to_expiry_or_a_token_not_active_is_an_item():
    api = TokenApi({
        (DEPLOY_TOKEN, VERIFY_USER): verified(expires="2026-11-20T00:00:00Z"),
        (ANALYTICS_TOKEN, VERIFY_USER): verified(status="disabled"),
        (DEPLOY_TOKEN, REGISTRAR): Resp(200, json_data={"success": True, "result": {
            "expires_at": "2026-11-25T12:00:00Z", "auto_renew": False}}),
    })
    result = resilience.run_checks(FIRST, ENV, api, domain="awardwatch.ca", now=FIRST_NOW)
    assert [result[k]["state"] for k in ("deploy_token", "analytics_token", "domain")] == ["expiring", "inactive", "expiring"]
    assert result["items"] == [
        "The deploy token (CLOUDFLARE_API_TOKEN) expires 2026-11-20 (18 days): make a new one and replace the secret",
        "The analytics token (CLOUDFLARE_ANALYTICS_TOKEN) is disabled, not active",
        "The domain awardwatch.ca expires 2026-11-25 (24 days); auto-renew is off",
    ]


def test_an_account_owned_token_is_verified_at_the_account_address():
    api = TokenApi({
        (DEPLOY_TOKEN, VERIFY_USER): refused(1000, "Invalid API Token", 401),
        (DEPLOY_TOKEN, VERIFY_ACCOUNT): verified(expires="2027-01-01T00:00:00Z"),
    })
    result = resilience.run_checks(FIRST, {**ENV, "CLOUDFLARE_ANALYTICS_TOKEN": ""}, api, domain="awardwatch.ca", now=FIRST_NOW)
    assert result["deploy_token"]["state"] == "ok"
    assert result["analytics_token"] == {"state": "not set"}


def test_checks_that_get_no_readable_answer_are_unknown_and_name_no_token():
    api = TokenApi({
        (DEPLOY_TOKEN, VERIFY_USER): refused(1000, f"Invalid API Token {DEPLOY_TOKEN}", 401),
        (DEPLOY_TOKEN, VERIFY_ACCOUNT): ConnectionError("reset"),
        (ANALYTICS_TOKEN, VERIFY_USER): Resp(500, "oops"),
        (DEPLOY_TOKEN, REGISTRAR): Resp(200, json_data={"success": True, "result": {"auto_renew": True}}),
    })
    result = resilience.run_checks(FIRST, ENV, api, domain="awardwatch.ca", now=FIRST_NOW)
    assert [result[k]["state"] for k in ("deploy_token", "analytics_token", "domain")] == ["unknown"] * 3
    assert result["items"] == []
    text = json.dumps(result)
    assert DEPLOY_TOKEN not in text and ANALYTICS_TOKEN not in text and "[token]" in text


def test_checks_command_writes_its_file_and_logs_no_token(tmp_path, monkeypatch, caplog):
    api = TokenApi({(DEPLOY_TOKEN, VERIFY_USER): verified(expires="2026-11-10T00:00:00Z")})
    monkeypatch.setattr(nightly, "_session", lambda: api)
    for name, value in ENV.items():
        monkeypatch.setenv(name, value)
    out = tmp_path / "checks.json"
    with caplog.at_level(logging.INFO):
        assert nightly.main(["checks", "--today", "2026-11-01", "--domain", "awardwatch.ca", "--out", str(out)]) == 0
    written = json.loads(out.read_text())
    assert written["due"] is True and written["deploy_token"]["state"] == "expiring" and len(written["items"]) == 1
    assert DEPLOY_TOKEN not in caplog.text and ANALYTICS_TOKEN not in caplog.text
    assert nightly.main(["checks", "--today", "2026-11-02", "--out", str(out)]) == 0
    assert json.loads(out.read_text())["due"] is False


def test_the_domain_comes_from_the_site_address():
    assert resilience.domain_of("https://awardwatch.ca") == "awardwatch.ca"
    assert resilience.domain_of("https://awardwatch.example") == ""
    assert resilience.domain_of("") == ""


# -- status, attention items and the issue ------------------------------------


def test_status_records_the_resilience_outcomes(tmp_path):
    db = tmp_path / "awardwatch.sqlite"
    make_db(db)
    steps = {"restore": "success", "pipeline": "success", "deploy": "success"}
    checks = {"due": True, "items": ["The domain awardwatch.ca expires 2026-11-25 (24 days); auto-renew is off"]}
    status = nightly.run_status(db, "2000-01-01T00:00:00Z", {"problems": []}, steps, now=NOW,
                                restore_info={"source": "weekly", "weekly_key": "backups/weekly/db-slot-4.sqlite.gz",
                                              "weekly_uploaded": "2026-10-18T00:51:30+00:00", "counts": {"organizations": 3}},
                                smoke={"verdict": "broken", "detail": "/ answered 500 and 500"},
                                rollback="rolled back", version_before=VERSION_A, checks=checks)
    assert status["steps"] == steps
    assert status["restore"] == {"source": "weekly", "weekly_key": "backups/weekly/db-slot-4.sqlite.gz",
                                 "weekly_uploaded": "2026-10-18T00:51:30+00:00"}
    assert (status["smoke"], status["rollback"], status["deploy_rolled_back"]) == ("broken", "rolled back", True)
    assert status["version_before"] == VERSION_A and status["checks"] == checks
    # The site was broken tonight even though it was put back.
    assert status["ok"] is False
    calm = nightly.run_status(db, "2000-01-01T00:00:00Z", {"problems": []}, steps, now=NOW,
                              smoke={"verdict": "unverifiable", "detail": "/: 403 from the edge"}, rollback="ignored")
    assert (calm["smoke"], calm["rollback"], calm["deploy_rolled_back"], calm["ok"]) == ("unverifiable", "not needed", False, True)
    bare = nightly.run_status(db, None, None, {})
    assert (bare["smoke"], bare["rollback"], bare["restore"], bare["version_before"]) == ("not run", "not needed", {"source": "not run"}, None)
    assert bare["checks"]["due"] is None and bare["deploy_rolled_back"] is False
    odd = nightly.run_status(db, None, None, {}, smoke={"verdict": "fine"}, version_before="$(id)")
    assert (odd["smoke"], odd["version_before"]) == ("not run", None)


def test_status_command_reads_the_new_files(tmp_path):
    db = tmp_path / "awardwatch.sqlite"
    make_db(db)
    deploy = tmp_path / "deploy"
    deploy.mkdir()
    (deploy / "smoke.json").write_text(json.dumps({"verdict": "broken", "detail": "/data answered 500 and 500"}))
    (deploy / "rollback.txt").write_text("failed\n")
    (deploy / "version_before.txt").write_text(VERSION_B + "\n")
    (tmp_path / "restore.json").write_text(json.dumps({"source": "backup", "message": "restored", "counts": {}}))
    (tmp_path / "checks.json").write_text(json.dumps({"due": False, "date": "2026-10-22", "items": []}))
    out = tmp_path / "status.json"
    assert nightly.main(["status", "--db", str(db), "--restore", str(tmp_path / "restore.json"),
                         "--smoke", str(deploy / "smoke.json"), "--rollback-outcome", str(deploy / "rollback.txt"),
                         "--version-before", str(deploy / "version_before.txt"), "--checks", str(tmp_path / "checks.json"),
                         "--step", "deploy=success", "--out", str(out)]) == 0
    written = json.loads(out.read_text())
    assert (written["smoke"], written["rollback"], written["deploy_rolled_back"]) == ("broken", "failed", False)
    assert written["restore"] == {"source": "backup"} and written["checks"]["due"] is False
    assert written["steps"] == {"deploy": "success"} and written["version_before"] == VERSION_B


def test_attention_items_keep_the_existing_wording():
    status = {
        "stages": [{"source": "awards", "ok": False, "detail": "HTTP 503"}, {"source": "tenders", "ok": True}],
        "search_sync": "failed", "views_rollup": "failed",
    }
    assert resilience.attention_items(status) == [
        "awards: HTTP 503",
        "Search database sync: failed (sent again next run)",
        "Audience roll-up: failed (caught up next run)",
    ]
    assert resilience.attention_items(None) == ["no run status was written"]
    assert resilience.attention_items({"stages": [], "search_sync": "not run", "smoke": "unverifiable"}) == []


def test_only_an_indexnow_rejection_is_an_item():
    rejected = {"stages": [], "indexnow": "rejected (403)"}
    assert resilience.attention_items(rejected) == ["IndexNow: rejected; check the key file"]
    for outcome in ("submitted 613 URLs", "rate limited", "failed", "off", "dry run (12 URLs)", "not run", None, 403):
        assert resilience.attention_items({"stages": [], "indexnow": outcome}) == []
    # A status from before the field existed.
    assert resilience.attention_items({"stages": []}) == []


# -- the weekly export of the accounts database and the tests job's decision ---

MAIN = "a" * 40
LIVE = "b" * 40
BACKUP_ITEM = ("Accounts database backup: the weekly export failed, so the newest copy in R2 "
               "(backups/weekly/accounts-latest.sql.gz) is an earlier week's, or there is none")


def test_only_a_failed_export_of_the_accounts_database_is_an_item():
    assert resilience.attention_items({"stages": [], "accounts_backup": "failed"}) == [BACKUP_ITEM]
    for outcome in ("saved", "not due", "not run", None, 0):
        assert resilience.attention_items({"stages": [], "accounts_backup": outcome}) == [], outcome
    assert resilience.attention_items({"stages": []}) == []


def test_a_night_that_ran_the_live_commit_is_an_item_naming_the_checks_and_both_commits():
    fallback = {"verdict": "fallback", "failed": ["worker", "pipeline"], "main": MAIN, "ran": LIVE}
    assert resilience.attention_items({"stages": [], "tests": fallback}) == [
        f"The tests failed on main (the Worker suite, the pipeline suite) at {MAIN[:12]}; tonight's refresh ran "
        f"from {LIVE[:12]}, the commit that was live"]
    # The live commit was main's own: the night ran main, and the item says so.
    same = {**fallback, "failed": ["mail"], "ran": MAIN}
    assert resilience.attention_items({"stages": [], "tests": same}) == [
        f"The tests failed on main (the mail suite) at {MAIN[:12]}, which is also the commit that was live, so "
        f"tonight's refresh ran from main with its tests failing"]
    # Odd fields are read as unknown, never trusted onto the item.
    odd = {"verdict": "fallback", "failed": ["$(id)", "typecheck"], "main": "not a commit", "ran": None}
    assert resilience.attention_items({"stages": [], "tests": odd}) == [
        "The tests failed on main (the typecheck) at an unknown commit; tonight's refresh ran from an unknown "
        "commit, the commit that was live"]
    # Passed, not run, an absent field or one of another shape: nothing.
    for tests in ({"verdict": "passed", "failed": [], "main": MAIN, "ran": MAIN}, {"verdict": "not run"}, None,
                  "fallback", ["fallback"]):
        assert resilience.attention_items({"stages": [], "tests": tests}) == [], tests


def test_the_status_carries_the_two_fields_and_neither_changes_ok(tmp_path):
    db = tmp_path / "awardwatch.sqlite"
    make_db(db)
    steps = {"restore": "success", "pipeline": "success", "deploy": "success"}
    status = nightly.run_status(db, "2000-01-01T00:00:00Z", {"problems": []}, steps, now=NOW,
                                smoke={"verdict": "ok", "detail": "5 pages answered 200"}, accounts_backup="failed",
                                tests={"verdict": "fallback", "failed": "worker,pipeline", "main": MAIN, "ran": LIVE})
    assert status["accounts_backup"] == "failed"
    assert status["tests"] == {"verdict": "fallback", "failed": ["worker", "pipeline"], "main": MAIN, "ran": LIVE}
    assert len(resilience.attention_items(status)) == 2
    # A fallback night that deployed is a finished night: the later slots skip it.
    day = nightly.run_status(db, STARTED, {"problems": []}, steps, now=datetime(2026, 10, 22, 14, 48, tzinfo=timezone.utc),
                             smoke={"verdict": "ok", "detail": "5 pages answered 200"},
                             tests={"verdict": "fallback", "failed": "worker,pipeline", "main": MAIN, "ran": LIVE})
    assert status["ok"] is True and day["ok"] is True
    assert resilience.gate(day, datetime(2026, 10, 22, 16, 30, tzinfo=timezone.utc))[0] is True
    bare = nightly.run_status(db, None, None, {})
    assert bare["accounts_backup"] == "not run"
    assert bare["tests"] == {"verdict": "not run", "failed": [], "main": None, "ran": None}


@pytest.mark.parametrize("raw, read", [
    ({"verdict": "passed", "failed": "", "main": MAIN, "ran": MAIN},
     {"verdict": "passed", "failed": [], "main": MAIN, "ran": MAIN}),
    # The checks in their own order, unknown names dropped.
    ({"verdict": "fallback", "failed": "pipeline,rm -rf,typecheck", "main": MAIN, "ran": LIVE},
     {"verdict": "fallback", "failed": ["typecheck", "pipeline"], "main": MAIN, "ran": LIVE}),
    ({"verdict": "fallback", "failed": ["worker"], "main": MAIN.upper(), "ran": LIVE[:12]},
     {"verdict": "fallback", "failed": [], "main": None, "ran": None}),
    # A blocked night runs no refresh; a verdict from no job or of another word reads as not run.
    ({"verdict": "blocked", "failed": "worker", "main": MAIN, "ran": ""}, {"verdict": "not run", "failed": [], "main": None, "ran": None}),
    ({"verdict": "", "failed": "", "main": "", "ran": ""}, {"verdict": "not run", "failed": [], "main": None, "ran": None}),
    (None, {"verdict": "not run", "failed": [], "main": None, "ran": None}),
    ([1, 2], {"verdict": "not run", "failed": [], "main": None, "ran": None}),
])
def test_the_tests_outcome_reads_only_its_own_shape(raw, read):
    assert nightly.tests_outcome(raw) == read


def test_status_command_reads_the_export_outcome_and_the_tests_file(tmp_path):
    db = tmp_path / "awardwatch.sqlite"
    make_db(db)
    backup, tests = tmp_path / "last_outcome.txt", tmp_path / "outcome.json"
    backup.write_text("saved\n", encoding="utf-8")
    tests.write_text(json.dumps({"verdict": "fallback", "failed": "mail", "main": MAIN, "ran": LIVE}), encoding="utf-8")
    out = tmp_path / "status.json"
    assert nightly.main(["status", "--db", str(db), "--accounts-backup-outcome", str(backup), "--tests", str(tests),
                         "--step", "deploy=success", "--out", str(out)]) == 0
    written = json.loads(out.read_text(encoding="utf-8"))
    assert written["accounts_backup"] == "saved"
    assert written["tests"] == {"verdict": "fallback", "failed": ["mail"], "main": MAIN, "ran": LIVE}
    # Files the steps did not write: the status says so and nothing needs attention for them.
    assert nightly.main(["status", "--db", str(db), "--accounts-backup-outcome", str(tmp_path / "none.txt"),
                         "--tests", str(tmp_path / "none.json"), "--step", "deploy=success", "--out", str(out)]) == 0
    written = json.loads(out.read_text(encoding="utf-8"))
    assert written["accounts_backup"] == "not run" and written["tests"]["verdict"] == "not run"
    # Without a started file the status has a stage of its own; the two fields add nothing.
    assert resilience.attention_items({**written, "stages": []}) == []



def test_a_broken_link_is_an_item_only_when_most_of_one_kind_to_one_host_broke():
    links = [{"kind": "grant", "ref": f"ised:G-{i}", "status": 404, "first": True,
              "url": f"https://search.open.canada.ca/grants/record/ised%2CG-{i}%2Ccurrent"} for i in range(2)]
    grants = "grant search.open.canada.ca"
    # A record or two gone at the source is the notice's, never an item.
    assert resilience.attention_items({"stages": [], "link_sample_broken": links,
                                       "link_sample_hosts": {grants: {"answered": 7, "broken": 2}}}) == []
    assert resilience.scheme_item(None) is None and resilience.scheme_item({grants: "x"}) is None
    # Two of two is too few to tell a scheme from chance; three of three is not; four of six is too small a share.
    assert resilience.scheme_item({grants: {"answered": 2, "broken": 2}}) is None
    assert resilience.scheme_item({grants: {"answered": 6, "broken": 4}}) is None
    assert resilience.scheme_item({grants: {"answered": 3, "broken": 3}}) is not None
    # One host's half of a kind is enough, whatever the other host answered.
    status = {"stages": [], "link_sample_broken": links,
              "link_sample_hosts": {"tender achatscanada.canada.ca": {"answered": 4, "broken": 4},
                                    "tender canadabuys.canada.ca": {"answered": 3, "broken": 0},
                                    grants: {"answered": 5, "broken": 4}, "award canadabuys.canada.ca": {"answered": 7, "broken": 1}}}
    [item] = resilience.attention_items(status)
    assert item == ("Outbound links: 4 of 5 grant links to search.open.canada.ca, 4 of 4 tender links to "
                    "achatscanada.canada.ca sampled tonight answered 404 or 410, so the address the site builds may have "
                    "changed; status.json link_sample_broken has the addresses")
    assert resilience.scheme_item({"portal": {"answered": 6, "broken": 6}}) == (
        "Outbound links: 6 of 6 portal links sampled tonight answered 404 or 410, so the address the site builds may "
        "have changed; status.json link_sample_broken has the addresses")
    assert "https://" not in item
    # The outcome alone, or a status from before the fields existed, is no item.
    for status in ({"stages": [], "link_sample": "checked 40, 0 broken", "link_sample_broken": []},
                   {"stages": [], "link_sample": "failed"}, {"stages": []}):
        assert resilience.attention_items(status) == []

def test_attention_items_for_a_rollback_a_weekly_restore_and_the_checks():
    status = {"stages": [], "smoke": "broken", "smoke_detail": "/ answered 500 and 500", "deploy_rolled_back": True,
              "version_before": VERSION_A, "restore": {"source": "weekly", "weekly_key": "backups/weekly/db-slot-4.sqlite.gz",
                                                       "weekly_uploaded": "2026-10-18T00:51:30+00:00"},
              "checks": {"due": True, "items": ["The domain awardwatch.ca expires 2026-11-25 (24 days); auto-renew is off"]}}
    assert resilience.attention_items(status) == [
        f"Deploy rolled back: the site answered with server errors after the deploy (/ answered 500 and 500); "
        f"the Worker is back on version {VERSION_A}, with the previous data, and a later run tries again",
        "Restored from the weekly snapshot backups/weekly/db-slot-4.sqlite.gz (uploaded 2026-10-18T00:51:30+00:00): "
        "both nightly backups were missing or damaged; the records published since that snapshot are read again "
        "from the source files by this and the next runs, and the first-seen dates of that week are the dates of "
        "the re-read",
        "Expiry check: The domain awardwatch.ca expires 2026-11-25 (24 days); auto-renew is off",
    ]
    stuck = {"stages": [], "smoke": "broken", "smoke_detail": "/data answered 502 and 500", "deploy_rolled_back": False,
             "rollback": "no version recorded"}
    assert resilience.attention_items(stuck) == [
        "Deploy broken: the site answered with server errors after the deploy (/data answered 502 and 500) "
        "and was not rolled back (no version recorded)",
    ]


def test_the_issue_texts():
    texts = resilience.issue_texts(["awards: HTTP 503", "views: failed"], "https://github.com/o/r/actions/runs/7", "2026-10-22")
    assert texts["title"] == "Nightly run needs attention"
    assert texts["body"] == (
        "The nightly run of 2026-10-22 found 2 items needing attention:\n\n"
        "1. awards: HTTP 503\n2. views: failed\n\n"
        "Run: https://github.com/o/r/actions/runs/7\n\n"
        "Each run updates this issue while an item remains, and the first run with none closes it.\n"
    )
    assert texts["comment"] == (
        "The run of 2026-10-22 still finds:\n\n1. awards: HTTP 503\n2. views: failed\n\n"
        "Run: https://github.com/o/r/actions/runs/7\n"
    )
    assert texts["close"] == "The run of 2026-10-22 finished with nothing needing attention: https://github.com/o/r/actions/runs/7\n"
    assert "found 1 item needing" in resilience.issue_texts(["x"], "u", "d")["body"]
    for text in texts.values():
        assert chr(0x2014) not in text


def test_attention_command_writes_the_issue_texts_and_its_exit_code(tmp_path, capsys):
    status = tmp_path / "status.json"
    status.write_text(json.dumps({"run_at": "2026-10-22T00:48:10+00:00", "stages": [], "search_sync": "failed"}))
    out = tmp_path / "attention"
    assert nightly.main(["attention", "--status", str(status), "--run-url", "https://example.org/run/1", "--out-dir", str(out)]) == 1
    assert capsys.readouterr().out == "ATTENTION: Search database sync: failed (sent again next run)\n"
    assert (out / "items.txt").read_text() == "Search database sync: failed (sent again next run)\n"
    assert (out / "body.md").read_text().startswith("The nightly run of 2026-10-22 found 1 item needing attention:")
    assert (out / "title.txt").read_text() == "Nightly run needs attention"
    status.write_text(json.dumps({"run_at": "2026-10-23T00:48:10+00:00", "stages": []}))
    assert nightly.main(["attention", "--status", str(status), "--run-url", "https://example.org/run/2", "--out-dir", str(out)]) == 0
    assert (out / "items.txt").read_text() == ""
    assert (out / "close.md").read_text() == "The run of 2026-10-23 finished with nothing needing attention: https://example.org/run/2\n"
    assert nightly.main(["attention", "--status", str(tmp_path / "none.json"), "--run-url", "u", "--out-dir", str(out)]) == 1
    assert (out / "items.txt").read_text() == "no run status was written\n"


NOTICES = [
    {"source": "buyers", "detail": "a buyer spelling no seed maps: Canadian Space Agency (CSA2)"},
    {"source": "contracts", "detail": "the contracts stage is not built yet"},
    {"source": "lobbying", "detail": "the registry refused the download (403)"},
]


def test_notices_are_information_never_items_needing_attention():
    status = {"run_at": "2026-10-27T00:48:10+00:00", "ok": True, "stages": [{"source": "buyers", "ok": True}],
              "notices": NOTICES + [{"source": "x"}, "junk"]}
    assert resilience.attention_items(status) == []
    assert resilience.notice_items(status) == [
        "buyers: a buyer spelling no seed maps: Canadian Space Agency (CSA2)",
        "contracts: the contracts stage is not built yet",
        "lobbying: the registry refused the download (403)",
    ]
    assert resilience.notice_items(None) == []
    # A failed stage beside them is still an item needing attention.
    failed = {**status, "stages": [{"source": "awards", "ok": False, "detail": "HTTP 503"}]}
    assert resilience.attention_items(failed) == ["awards: HTTP 503"]


def test_the_attention_command_passes_with_notices_alone_and_prints_them(tmp_path, capsys):
    status = tmp_path / "status.json"
    status.write_text(json.dumps({"run_at": "2026-10-27T00:48:10+00:00", "ok": True, "stages": [], "notices": NOTICES}))
    out = tmp_path / "attention"
    assert nightly.main(["attention", "--status", str(status), "--run-url", "u", "--out-dir", str(out)]) == 0
    printed = capsys.readouterr().out
    assert printed.startswith("NOTICE: buyers: a buyer spelling no seed maps")
    assert "ATTENTION" not in printed
    # Nothing for the issue: the step neither opens nor updates it.
    assert (out / "items.txt").read_text() == ""


def test_the_notices_command_writes_the_section_for_last_run(tmp_path, capsys):
    status = tmp_path / "status.json"
    status.write_text(json.dumps({"run_at": "2026-10-27T00:48:10+00:00", "stages": [], "notices": NOTICES}))
    assert nightly.main(["notices", "--status", str(status)]) == 0
    assert capsys.readouterr().out == (
        "Notices from this run (information; nothing failed):\n\n"
        "- buyers: a buyer spelling no seed maps: Canadian Space Agency (CSA2)\n"
        "- contracts: the contracts stage is not built yet\n"
        "- lobbying: the registry refused the download (403)\n"
    )
    status.write_text(json.dumps({"run_at": "2026-10-27T00:48:10+00:00", "stages": []}))
    assert nightly.main(["notices", "--status", str(status)]) == 0
    assert nightly.main(["notices", "--status", str(tmp_path / "none.json")]) == 0
    assert capsys.readouterr().out == ""


def test_the_workflow_keeps_notices_out_of_the_attention_step_and_records_them():
    text = (Path(__file__).resolve().parents[2] / ".github" / "workflows" / "nightly.yml").read_text(encoding="utf-8")
    record = text.split("- name: Record the run so the schedule stays enabled", 1)[1].split("\n      - ", 1)[0]
    assert ("python -m awardwatch_pipeline.nightly notices --status data/out/status.json > data/out/notices.md "
            "2>/dev/null || true") in record
    assert "cat data/out/notices.md >> LAST_RUN.md" in record
    attention = text.split("- name: Items needing attention", 1)[1].split("\n      - ", 1)[0]
    assert "exit $code" in attention and "notices" not in attention.split("run: |", 1)[1]


def test_a_clean_night_with_the_new_fields_has_no_items(tmp_path):
    db = tmp_path / "awardwatch.sqlite"
    make_db(db)
    conn = connect(db)
    log_run(conn, "export", detail="static {}")
    conn.close()
    status = nightly.run_status(db, "2000-01-01T00:00:00Z", {"problems": []},
                                {"restore": "success", "deploy": "success"}, now=NOW,
                                restore_info={"source": "backup"}, smoke={"verdict": "ok", "detail": "4 pages"},
                                checks={"due": True, "items": [], "domain": {"state": "unknown"}})
    assert status["ok"] is True and resilience.attention_items(status) == []
