"""The workflow's restore decision, its checks before deploy and save, the backup in parts, and the status file."""

import gzip
import hashlib
import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from datetime import date, datetime, timezone

import pytest

from awardwatch_pipeline import config, nightly, organizations, resilience
from awardwatch_pipeline.db import connect, log_run

NOW = "2026-10-18T00:00:00Z"


def make_db(path, organizations_n=3, tenders=2):
    """A database built from the schema: suppliers and open tenders."""
    conn = connect(path)
    for i in range(organizations_n):
        organizations.upsert(conn, f"Supplier {i} Ltd", source="awards", province="BC", now=NOW)
    for i in range(tenders):
        conn.execute(
            "INSERT INTO tenders (reference, amendment, title_en, status, source_file, first_seen, last_seen) "
            "VALUES (?, 0, 'Snow removal', 'open', 'new.csv', ?, ?)",
            (f"cb-100-{i:08d}", NOW[:10], NOW[:10]),
        )
    conn.commit()
    conn.close()


def download(folder, key, *, body=None, exit_code=0, log=""):
    folder.mkdir(parents=True, exist_ok=True)
    if body is not None:
        (folder / key).write_bytes(body)
    (folder / f"{key}.exit").write_text(str(exit_code), encoding="utf-8")
    (folder / f"{key}.log").write_text(log, encoding="utf-8")


def gz_of(path) -> bytes:
    return gzip.compress(path.read_bytes())


MISSING = 'Downloading "awardwatch.sqlite.gz"\n✘ [ERROR] The specified key does not exist.\n'


def download_set(folder, key, gz: bytes, part_bytes: int, *, skip_manifest_check=False):
    """Lay out a set of parts and its manifest as the workflow's fetch_set leaves them."""
    src = folder.parent / f"{key}.whole"
    folder.mkdir(parents=True, exist_ok=True)
    src.write_bytes(gz)
    names = nightly.split_parts(src, folder, key, part_bytes)
    for name in [*names, key + nightly.PARTS_SUFFIX]:
        (folder / f"{name}.exit").write_text("0", encoding="utf-8")
        (folder / f"{name}.log").write_text("", encoding="utf-8")
    src.unlink()
    return names


# -- restore ------------------------------------------------------------------


def test_first_run_starts_empty_only_when_no_backup_exists(tmp_path):
    folder = tmp_path / "restore"
    download(folder, nightly.BACKUP, body=b"", exit_code=1, log=MISSING)
    download(folder, nightly.PREVIOUS, exit_code=1, log=MISSING)
    ok, source, message, counts = nightly.restore(folder, tmp_path / "awardwatch.sqlite")
    assert (ok, source) == (True, "none") and "first run" in message
    assert not (tmp_path / "awardwatch.sqlite").exists()


def test_first_run_with_both_manifests_and_files_missing(tmp_path):
    folder = tmp_path / "restore"
    for key in (nightly.BACKUP, nightly.PREVIOUS):
        download(folder, key + nightly.PARTS_SUFFIX, exit_code=1, log=MISSING)
        download(folder, key, exit_code=1, log=MISSING)
    ok, source, message, _ = nightly.restore(folder, tmp_path / "awardwatch.sqlite")
    assert (ok, source) == (True, "none") and "first run" in message


def test_an_outage_stops_the_run_instead_of_starting_empty(tmp_path):
    folder = tmp_path / "restore"
    download(folder, nightly.BACKUP, exit_code=1, log="✘ [ERROR] A request to the Cloudflare API failed. (503)")
    download(folder, nightly.PREVIOUS, exit_code=1, log=MISSING)
    ok, source, message, _ = nightly.restore(folder, tmp_path / "awardwatch.sqlite")
    assert not ok and "download failed" in message and "503" in message


def test_a_manifest_that_failed_to_download_never_falls_back_to_the_single_file(tmp_path):
    src = tmp_path / "src.sqlite"
    make_db(src)
    folder = tmp_path / "restore"
    download(folder, nightly.BACKUP + nightly.PARTS_SUFFIX, exit_code=1, log="[ERROR] (503)")
    download(folder, nightly.BACKUP, body=gz_of(src))
    download(folder, nightly.PREVIOUS, exit_code=1, log=MISSING)
    ok, _, message, _ = nightly.restore(folder, tmp_path / "awardwatch.sqlite")
    assert not ok and "manifest: download failed" in message


def test_a_good_single_file_backup_is_restored_with_its_counts(tmp_path):
    src = tmp_path / "src.sqlite"
    make_db(src)
    folder = tmp_path / "restore"
    download(folder, nightly.BACKUP + nightly.PARTS_SUFFIX, exit_code=1, log=MISSING)
    download(folder, nightly.BACKUP, body=gz_of(src))
    download(folder, nightly.PREVIOUS, exit_code=1, log=MISSING)
    ok, source, _, counts = nightly.restore(folder, tmp_path / "awardwatch.sqlite")
    assert (ok, source) == (True, "backup")
    assert counts["organizations"] == 3 and counts["tenders"] == 2


def test_a_backup_in_parts_is_joined_and_restored(tmp_path):
    src = tmp_path / "src.sqlite"
    make_db(src, organizations_n=40, tenders=30)
    gz = gz_of(src)
    folder = tmp_path / "restore"
    names = download_set(folder, nightly.BACKUP, gz, part_bytes=max(len(gz) // 4, 1))
    assert len(names) >= 4 and names[0] == "awardwatch.sqlite.gz.000"
    download(folder, nightly.PREVIOUS, exit_code=1, log=MISSING)
    ok, source, _, counts = nightly.restore(folder, tmp_path / "awardwatch.sqlite")
    assert (ok, source) == (True, "backup")
    assert counts["organizations"] == 40 and counts["tenders"] == 30
    # The joined gzip is left where the save step's prev-set reads it.
    assert (folder / nightly.BACKUP).read_bytes() == gz


def test_a_tampered_part_falls_back_to_the_previous_set(tmp_path):
    src = tmp_path / "src.sqlite"
    make_db(src, organizations_n=20)
    gz = gz_of(src)
    folder = tmp_path / "restore"
    names = download_set(folder, nightly.BACKUP, gz, part_bytes=max(len(gz) // 3, 1))
    part = folder / names[1]
    data = bytearray(part.read_bytes())
    data[0] ^= 0xFF
    part.write_bytes(bytes(data))
    state, detail = nightly._candidate(folder, nightly.BACKUP)
    assert state == "unusable" and detail == f"{names[1]} does not match its manifest (an upload stopped part way?)"
    download_set(folder, nightly.PREVIOUS, gz, part_bytes=max(len(gz) // 2, 1))
    ok, source, _, counts = nightly.restore(folder, tmp_path / "awardwatch.sqlite")
    assert (ok, source) == (True, "previous") and counts["organizations"] == 20


def test_a_missing_part_makes_the_set_unusable(tmp_path):
    src = tmp_path / "src.sqlite"
    make_db(src)
    gz = gz_of(src)
    folder = tmp_path / "restore"
    names = download_set(folder, nightly.BACKUP, gz, part_bytes=max(len(gz) // 3, 1))
    (folder / names[-1]).unlink()
    (folder / f"{names[-1]}.exit").write_text("1", encoding="utf-8")
    (folder / f"{names[-1]}.log").write_text(MISSING, encoding="utf-8")
    assert nightly._candidate(folder, nightly.BACKUP) == ("unusable", f"{names[-1]} is listed but not in R2")
    download(folder, nightly.PREVIOUS, exit_code=1, log=MISSING)
    ok, _, message, _ = nightly.restore(folder, tmp_path / "awardwatch.sqlite")
    # R2 answered for both, the newest set is damaged, and no weekly source is
    # given (no token): the run stops rather than starting empty.
    assert not ok and "is listed but not in R2" in message


def test_a_part_whose_download_failed_leaves_the_set_unknown(tmp_path):
    src = tmp_path / "src.sqlite"
    make_db(src)
    gz = gz_of(src)
    folder = tmp_path / "restore"
    names = download_set(folder, nightly.BACKUP, gz, part_bytes=max(len(gz) // 2, 1))
    (folder / f"{names[0]}.exit").write_text("1", encoding="utf-8")
    (folder / f"{names[0]}.log").write_text("[ERROR] (524)", encoding="utf-8")
    state, detail = nightly._candidate(folder, nightly.BACKUP)
    assert state == "failed" and "524" in detail


def test_a_manifest_naming_something_else_is_unusable(tmp_path):
    folder = tmp_path / "restore"
    folder.mkdir()
    sha = "0" * 64
    for text in (f"{sha}  ../../etc/passwd\n", f"{sha}  awardwatch.sqlite.gz.001\n", "not a manifest\n", ""):
        download(folder, nightly.BACKUP + nightly.PARTS_SUFFIX, body=text.encode() or b"\n")
        state, _ = nightly._candidate(folder, nightly.BACKUP)
        assert state == "unusable", text


@pytest.mark.parametrize("damage", ["truncated", "not gzip", "not sqlite"])
def test_a_damaged_backup_falls_back_to_the_previous_one(tmp_path, damage):
    src = tmp_path / "src.sqlite"
    make_db(src)
    good = gz_of(src)
    bad = {"truncated": good[: len(good) // 2], "not gzip": b"<html>oops</html>", "not sqlite": gzip.compress(b"x" * 5000)}[damage]
    folder = tmp_path / "restore"
    download(folder, nightly.BACKUP, body=bad)
    download(folder, nightly.PREVIOUS, body=good)
    ok, source, _, _ = nightly.restore(folder, tmp_path / "awardwatch.sqlite")
    assert (ok, source) == (True, "previous")


def test_both_backups_damaged_stops_the_run(tmp_path):
    folder = tmp_path / "restore"
    download(folder, nightly.BACKUP, body=b"\x1f\x8b broken")
    download(folder, nightly.PREVIOUS, body=b"\x1f\x8b broken")
    ok, _, message, _ = nightly.restore(folder, tmp_path / "awardwatch.sqlite")
    assert not ok and "gzip" in message
    assert not (tmp_path / "awardwatch.sqlite").exists()


def test_restore_command_writes_its_record_and_exit_code(tmp_path):
    folder = tmp_path / "restore"
    download(folder, nightly.BACKUP, exit_code=1, log="network unreachable")
    download(folder, nightly.PREVIOUS, exit_code=1, log=MISSING)
    out = tmp_path / "restore.json"
    assert nightly.main(["restore", "--dir", str(folder), "--db", str(tmp_path / "awardwatch.sqlite"), "--out", str(out)]) == 1
    assert json.loads(out.read_text())["source"] == "none"


# -- verify -------------------------------------------------------------------


def write_export(static, organizations_n=3, mtime=None):
    (static / "tenders").mkdir(parents=True)
    (static / "profiles").mkdir()
    (static / "sitemaps").mkdir()
    (static / "stats.json").write_text(json.dumps({"data_as_of": "2026-10-18",
                                                   "counts": {"organizations": organizations_n, "tenders_open": 2}}))
    (static / "tenders" / "open.json").write_text("[]")
    (static / "profiles" / "a00.json").write_text("{}")
    (static / "sitemaps" / "index.xml").write_text("<sitemapindex/>")
    if mtime is not None:
        os.utime(static / "stats.json", (mtime, mtime))


def test_a_sound_database_and_export_pass(tmp_path):
    db = tmp_path / "awardwatch.sqlite"
    make_db(db)
    write_export(tmp_path / "static")
    result = nightly.verify(db, tmp_path / "static", time.time() - 60, {"organizations": 3, "tenders": 2})
    assert result["db_ok"] and result["export_ok"] and result["problems"] == []


def test_a_database_that_lost_rows_is_not_saved(tmp_path):
    db = tmp_path / "awardwatch.sqlite"
    make_db(db, organizations_n=3, tenders=1)
    problems, _ = nightly.check_db(db, {"organizations": 3, "tenders": 2})
    assert problems == ["tenders fell from 2 to 1 rows"]
    empty = tmp_path / "empty.sqlite"
    connect(empty).close()
    problems, _ = nightly.check_db(empty, {"organizations": 90000, "tenders": 40000, "awards": 120000})
    assert len(problems) == 3


def test_contracts_and_grants_may_shrink_by_less_than_half(tmp_path):
    db = tmp_path / "awardwatch.sqlite"
    make_db(db)
    conn = connect(db)
    conn.executemany("INSERT INTO contracts (owner_org, reference, loaded_at) VALUES ('dnd-mdn', ?, ?)",
                     [(f"C-{i}", NOW) for i in range(60)])
    conn.commit()
    conn.close()
    assert nightly.check_db(db, {"contracts": 100})[0] == []
    assert nightly.check_db(db, {"contracts": 121})[0] == ["contracts fell from 121 to 60 rows"]


def test_a_missing_or_corrupt_database_is_not_saved(tmp_path):
    assert nightly.check_db(tmp_path / "nope.sqlite")[0] == ["the database file is missing or empty"]
    bad = tmp_path / "bad.sqlite"
    bad.write_bytes(b"SQLite format 3\x00" + b"\x00" * 50 + b"garbage" * 500)
    problems, _ = nightly.check_db(bad)
    assert problems and ("integrity" in problems[0] or "cannot be read" in problems[0])


def test_an_export_left_from_an_earlier_run_or_shrunk_is_not_deployed(tmp_path):
    static = tmp_path / "static"
    write_export(static, mtime=time.time() - 86400)
    assert "left over from an earlier run" in nightly.check_export(static, time.time())[0]
    assert nightly.check_export(tmp_path / "none", None) == ["no export was written"]
    shrunk = tmp_path / "shrunk"
    write_export(shrunk, organizations_n=10)
    assert "down from 90000" in " ".join(nightly.check_export(shrunk, None, before_organizations=90000))
    # None at all after a night that had some.
    gone = tmp_path / "gone"
    write_export(gone, organizations_n=0)
    assert "counts 0 organizations, down from 3" in " ".join(nightly.check_export(gone, None, before_organizations=3))


def test_no_organizations_is_allowed_only_when_the_restored_database_had_none(tmp_path):
    first = tmp_path / "first"
    write_export(first, organizations_n=0)
    (first / "profiles" / "a00.json").unlink()
    assert nightly.check_export(first, None, before_organizations=0) == []
    # With organizations counted, profiles must exist.
    write_export(tmp_path / "some", organizations_n=5)
    (tmp_path / "some" / "profiles" / "a00.json").unlink()
    assert nightly.check_export(tmp_path / "some", None) == ["no profile files were written"]


def test_an_export_without_its_required_files_is_not_deployed(tmp_path):
    static = tmp_path / "static"
    write_export(static)
    (static / "stats.json").write_text(json.dumps({"data_as_of": None, "counts": {"organizations": "3"}}))
    problems = nightly.check_export(static, None)
    assert "stats.json has no data date" in problems and "stats.json has no organization count" in problems
    (static / "stats.json").write_text(json.dumps({"data_as_of": "2026-10-18", "counts": {}}))
    assert any("stats.json cannot be read" in p for p in nightly.check_export(static, None))
    write_export(tmp_path / "b")
    (tmp_path / "b" / "tenders" / "open.json").write_text("{}")
    (tmp_path / "b" / "sitemaps" / "index.xml").unlink()
    assert nightly.check_export(tmp_path / "b", None) == ["tenders/open.json has the wrong shape",
                                                          "sitemaps/index.xml is missing"]
    write_export(tmp_path / "c")
    (tmp_path / "c" / "stats.json").unlink()
    assert nightly.check_export(tmp_path / "c", None) == ["stats.json is missing"]


def test_an_export_whose_sitemap_index_names_a_part_with_no_file_is_not_deployed(tmp_path):
    static = tmp_path / "static"
    write_export(static)
    parts = ["sitemap-open-tenders-1.xml", "sitemap-pages-1.xml", "sitemap-active-organizations-1.xml"]
    (static / "sitemaps" / "index.xml").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        + "\n".join(f"<sitemap><loc>https://awardwatch.ca/{p}</loc><lastmod>2026-10-18</lastmod></sitemap>" for p in parts)
        + "\n</sitemapindex>\n", encoding="utf-8")
    for p in parts:
        (static / "sitemaps" / p).write_text("<urlset/>", encoding="utf-8")
    assert nightly.check_export(static, None) == []
    (static / "sitemaps" / parts[1]).unlink()
    assert nightly.check_export(static, None) == ["sitemaps/index.xml names 1 parts with no file, first sitemap-pages-1.xml"]
    # The export's own index, read the same way, names files the folder holds.
    assert nightly.SITEMAP_PART_RE.findall(
        "<sitemap><loc>https://awardwatch.ca/sitemap-active-organizations-12.xml</loc></sitemap>") == [
        "sitemap-active-organizations-12.xml"]


def test_a_truncated_file_or_too_many_files_is_not_deployed(tmp_path, monkeypatch):
    static = tmp_path / "static"
    write_export(static)
    (static / "tenders" / "open.json").write_text('[{"reference":')
    assert any("tenders/open.json cannot be read" in p for p in nightly.check_export(static, None))
    monkeypatch.setattr(nightly, "MAX_FILES", 3)
    assert any("more than the 3" in p for p in nightly.check_export(static, None))


def test_the_file_count_and_size_limits(tmp_path, monkeypatch):
    assert nightly.MAX_FILES == 19_000 and nightly.MAX_FILE_BYTES == 25 * 1024 * 1024
    static = tmp_path / "static"
    write_export(static)
    for i in range(3):
        (static / "tenders" / f"{i:03x}.json").write_text("{}")
    assert nightly.check_export(static, None) == []
    monkeypatch.setattr(nightly, "MAX_FILES", 6)
    assert nightly.check_export(static, None) == ["7 files, more than the 6 a deploy can carry"]
    monkeypatch.setattr(nightly, "MAX_FILES", 19_000)
    monkeypatch.setattr(nightly, "MAX_FILE_BYTES", 150)
    (static / "tenders" / "big.json").write_text("[" + "0," * 100 + "0]")
    assert nightly.check_export(static, None) == ["1 files over 25 MiB, first tenders/big.json"]


def test_verify_command_writes_outputs_for_the_workflow(tmp_path, monkeypatch):
    db = tmp_path / "awardwatch.sqlite"
    make_db(db)
    write_export(tmp_path / "static")
    started = tmp_path / "run_started.txt"
    started.write_text(datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    restore = tmp_path / "restore.json"
    restore.write_text(json.dumps({"source": "backup", "counts": {"organizations": 3}}))
    gh = tmp_path / "gh_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(gh))
    out = tmp_path / "verify.json"
    assert nightly.main(["verify", "--db", str(db), "--static", str(tmp_path / "static"), "--started-file", str(started),
                         "--restore", str(restore), "--out", str(out)]) == 0
    assert gh.read_text() == "db_ok=true\nexport_ok=true\n"
    # With the export missing, the database is still saved and nothing is deployed.
    gh.unlink()
    assert nightly.main(["verify", "--db", str(db), "--static", str(tmp_path / "gone"), "--out", str(out)]) == 0
    assert gh.read_text() == "db_ok=true\nexport_ok=false\n"


# -- status -------------------------------------------------------------------


def test_status_lists_the_run_rows_failed_steps_and_checks(tmp_path):
    db = tmp_path / "awardwatch.sqlite"
    make_db(db)
    conn = connect(db)
    log_run(conn, "tenders", detail="read=new rows=10")
    log_run(conn, "awards", detail="HTTPError: 503", ok=False)
    conn.close()
    status = nightly.run_status(db, "2000-01-01T00:00:00Z", {"problems": ["stats.json has no organization count"]},
                                {"restore": "success", "pipeline": "failure", "deploy": "skipped", "save_db": "cancelled"})
    sources = [(s["source"], s["ok"]) for s in status["stages"]]
    assert ("workflow pipeline", False) in sources and ("workflow save_db", False) in sources
    assert ("tenders", True) in sources and ("awards", False) in sources and ("checks", False) in sources
    assert status["ok"] is False


def test_status_is_written_even_when_nothing_ran(tmp_path):
    status = nightly.run_status(tmp_path / "missing.sqlite", None, None, {"restore": "failure"})
    assert status["stages"] == [{"source": "workflow restore", "ok": False, "detail": nightly.STEP_DETAIL["restore"]}]
    assert status["ok"] is False
    out = tmp_path / "status.json"
    assert nightly.main(["status", "--db", str(tmp_path / "missing.sqlite"), "--started-file", str(tmp_path / "nope"),
                         "--verify", str(tmp_path / "nope"), "--step", "restore=failure", "--step", "pipeline=skipped",
                         "--out", str(out)]) == 0
    written = json.loads(out.read_text())
    assert written["ok"] is False and written["run_at"]
    # The status writer never creates a database where there was none.
    assert not (tmp_path / "missing.sqlite").exists()


def test_status_has_exactly_the_fields_the_site_and_the_gate_read(tmp_path):
    db = tmp_path / "awardwatch.sqlite"
    make_db(db)
    status = nightly.run_status(db, "2000-01-01T00:00:00Z", {"problems": []}, {"deploy": "success"})
    assert set(status) == {"run_at", "run_started", "stages", "steps", "search_sync", "records_sync", "intraday_lookup", "intraday_prune",
                           "intraday_lookup_bytes", "link_sample", "link_sample_broken", "link_sample_gone", "link_sample_hosts", "organization_review",
                           "views_rollup", "search_console", "search_console_detail", "index_sample",
                           "views_report", "indexnow", "funnel", "accounts_backup",
                           "tests", "downloads_prune", "interest", "restore", "smoke", "smoke_detail",
                           "version_before", "rollback", "deploy_rolled_back", "checks", "notices", "ok"}
    # No outcome file: the search database step did not run. The site's check reads the field.
    assert status["search_sync"] == "not run" and status["ok"] is True


def test_status_carries_the_notices_and_they_never_fail_the_run(tmp_path):
    db = tmp_path / "awardwatch.sqlite"
    make_db(db)
    conn = connect(db)
    log_run(conn, "contracts", detail="not built", notice="the contracts stage is not built yet")
    log_run(conn, "buyers", detail="ok", notice="unmapped spelling A | unmapped spelling B")
    conn.close()
    status = nightly.run_status(db, "2000-01-01T00:00:00Z", {"problems": []}, {"deploy": "success"})
    assert status["notices"] == [
        {"source": "contracts", "detail": "the contracts stage is not built yet"},
        {"source": "buyers", "detail": "unmapped spelling A"},
        {"source": "buyers", "detail": "unmapped spelling B"},
    ]
    assert status["ok"] is True


# Wrangler's answer to the workflow's count, as `d1 execute --remote --json` prints it.
INTEREST_ANSWER = Path(__file__).parent / "fixtures" / "d1_interest_count.json"


def test_status_says_the_alert_sign_ups_were_counted_and_never_holds_the_counts(tmp_path, capsys):
    db = tmp_path / "awardwatch.sqlite"
    make_db(db)
    out = tmp_path / "status.json"
    assert nightly.main(["status", "--db", str(db), "--interest", str(INTEREST_ANSWER), "--out", str(out)]) == 0
    status = json.loads(out.read_text(encoding="utf-8"))
    assert status["interest"] == "counted"
    assert status["notices"] == []
    # The status is printed in the public run log and saved to R2: the counts
    # reach neither, only the word.
    figures = tmp_path / "figures.json"
    figures.write_text(json.dumps([{"results": [{"n": 7301, "live": 7299}], "success": True}]), encoding="utf-8")
    capsys.readouterr()
    assert nightly.main(["status", "--db", str(db), "--interest", str(figures), "--out", str(out)]) == 0
    printed = capsys.readouterr()
    written = out.read_text(encoding="utf-8")
    assert json.loads(written)["interest"] == "counted"
    for shown in ("7301", "7,301", "7299", "7,299"):
        assert shown not in printed.out + printed.err + written, shown
    # Text Wrangler prints before its JSON is skipped.
    noisy = tmp_path / "noisy.json"
    noisy.write_text("Executing on remote database award-watch:\n" + INTEREST_ANSWER.read_text(encoding="utf-8"),
                     encoding="utf-8")
    assert nightly.read_interest(str(noisy)) == {"n": 12, "live": 11}


def test_an_unread_count_is_a_notice_never_an_item_needing_attention(tmp_path):
    db = tmp_path / "awardwatch.sqlite"
    make_db(db)
    garbled = tmp_path / "count.json"
    garbled.write_text("[ERROR] no such table: interest", encoding="utf-8")
    for path in (garbled, tmp_path / "missing.json"):
        out = tmp_path / "status.json"
        assert nightly.main(["status", "--db", str(db), "--started-file", str(tmp_path / "none"),
                             "--interest", str(path), "--step", "deploy=success", "--out", str(out)]) == 0
        status = json.loads(out.read_text(encoding="utf-8"))
        assert status["interest"] == "failed"
        assert {"source": "interest", "detail": nightly.INTEREST_NOTICE} in status["notices"]
        assert resilience.attention_items({**status, "stages": []}) == []
        assert any(item.startswith("interest: the alert sign-ups were not counted") for item in resilience.notice_items(status))
    # A status written without the count step (a run before it existed) says nothing about it.
    quiet = nightly.run_status(db, "2000-01-01T00:00:00Z", {"problems": []}, {"deploy": "success"})
    assert quiet["interest"] == "not run" and quiet["notices"] == [] and quiet["ok"] is True


@pytest.mark.parametrize("answer, counts", [
    ([{"results": [{"n": 0, "live": None}], "success": True}], {"n": 0, "live": 0}),  # SUM over no rows is null
    ([{"results": [{"n": 3, "live": 3}], "success": True}], {"n": 3, "live": 3}),
    ({"results": [{"n": 5, "live": 2}]}, {"n": 5, "live": 2}),
    ([{"results": [{"n": 2, "live": 3}], "success": True}], None),  # more live than rows
    ([{"results": [{"n": 2, "live": None}], "success": True}], None),
    ([{"results": [{"n": True, "live": 1}], "success": True}], None),
    ([{"results": [{"n": -1, "live": 0}], "success": True}], None),
    ([{"results": [{"n": 2, "live": 1}], "success": False}], None),
    ([{"results": [], "success": True}], None),
    ([{"results": [{"n": 1, "live": 1}]}, {"results": [{"n": 1, "live": 1}]}], None),
    ({"error": "no such table: interest"}, None),
])
def test_interest_counts_read_only_the_two_numbers_of_one_answer(answer, counts):
    assert nightly.interest_counts(answer) == counts


def test_a_clean_night_reports_ok(tmp_path):
    db = tmp_path / "awardwatch.sqlite"
    make_db(db)
    conn = connect(db)
    log_run(conn, "export", detail="static {}")
    conn.close()
    status = nightly.run_status(db, "2000-01-01T00:00:00Z", {"problems": []},
                                {"restore": "success", "pipeline": "success", "deploy": "success"})
    assert status["ok"] is True and [s["source"] for s in status["stages"]] == ["export"]


# -- pack ---------------------------------------------------------------------


def seed_for_pack(path, n=300):
    """A database built from the schema, with rows in tables the indexes cover."""
    make_db(path, organizations_n=n, tenders=n // 3)
    conn = connect(path)
    ids = [r[0] for r in conn.execute("SELECT id FROM organizations ORDER BY id")]
    conn.executemany(
        "INSERT INTO awards (reference, amendment, title_en, awarded, amount, organization_id, source_file, "
        "first_seen, last_seen) VALUES (?, 0, 'Consulting services', '2026-09-01', 12500.5, ?, 'fy.csv', ?, ?)",
        [(f"cb-200-{i:08d}", oid, NOW[:10], NOW[:10]) for i, oid in enumerate(ids)],
    )
    conn.commit()
    conn.close()


def counts_of(path) -> dict[str, int]:
    conn = sqlite3.connect(str(path))
    try:
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")]
        return {t: conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in tables}
    finally:
        conn.close()


def indexes_of(path) -> tuple[set[str], set[str]]:
    """(secondary indexes, automatic indexes of keys and UNIQUE constraints)."""
    conn = sqlite3.connect(str(path))
    try:
        rows = conn.execute("SELECT name, sql FROM sqlite_master WHERE type = 'index'").fetchall()
    finally:
        conn.close()
    return {n for n, sql in rows if sql}, {n for n, sql in rows if not sql}


def gunzip_to(src, dest):
    dest.write_bytes(gzip.decompress(src.read_bytes()))
    return dest


def joined(folder, base) -> bytes:
    entries = nightly.read_manifest(folder / (base + nightly.PARTS_SUFFIX), base)
    return b"".join((folder / name).read_bytes() for _, name in entries)


def test_the_schema_names_its_secondary_indexes_once_each():
    names = nightly.schema_indexes()
    assert len(names) == len(set(names)) >= 30
    assert {"idx_org_norm", "idx_awards_org", "idx_tenders_published", "idx_grants_bn"} <= set(names)


def test_split_parts_writes_numbered_parts_and_a_manifest(tmp_path):
    src = tmp_path / "x.gz"
    src.write_bytes(bytes(range(256)) * 10)  # 2,560 bytes
    names = nightly.split_parts(src, tmp_path / "out", "awardwatch.sqlite.gz", 1000)
    assert names == ["awardwatch.sqlite.gz.000", "awardwatch.sqlite.gz.001", "awardwatch.sqlite.gz.002"]
    assert [(tmp_path / "out" / n).stat().st_size for n in names] == [1000, 1000, 560]
    manifest = (tmp_path / "out" / "awardwatch.sqlite.gz.parts").read_text(encoding="utf-8")
    assert manifest == "".join(
        f"{hashlib.sha256((tmp_path / 'out' / n).read_bytes()).hexdigest()}  {n}\n" for n in names)
    assert joined(tmp_path / "out", "awardwatch.sqlite.gz") == src.read_bytes()
    # A file ending on a part boundary has no empty last part; a smaller set
    # replaces a larger one without leftovers.
    src.write_bytes(b"a" * 2000)
    names = nightly.split_parts(src, tmp_path / "out", "awardwatch.sqlite.gz", 1000)
    assert names == ["awardwatch.sqlite.gz.000", "awardwatch.sqlite.gz.001"]
    assert sorted(p.name for p in (tmp_path / "out").iterdir()) == [*names, "awardwatch.sqlite.gz.parts"]
    # One part is still a set: the site's daily check heads .000.
    src.write_bytes(b"small")
    assert nightly.split_parts(src, tmp_path / "one", "awardwatch.sqlite.gz", 1000) == ["awardwatch.sqlite.gz.000"]


def test_pack_drops_the_secondary_indexes_and_a_restored_copy_gets_them_back(tmp_path):
    db = tmp_path / "awardwatch.sqlite"
    seed_for_pack(db)
    # A write the job's time limit cut off before a checkpoint: committed, but
    # only in the write-ahead log beside the file.
    writer = connect(db)
    writer.execute("PRAGMA wal_autocheckpoint = 0")
    organizations.upsert(writer, "Late Writer Ltd", source="awards", province="AB", now=NOW)
    writer.commit()
    try:
        before = counts_of(db)
        secondary, automatic = indexes_of(db)
        assert len(secondary) == len(nightly.schema_indexes()) and automatic
        # A gzip of the file alone would lose the late row.
        (tmp_path / "alone.gz").write_bytes(gz_of(db))
        alone = counts_of(gunzip_to(tmp_path / "alone.gz", tmp_path / "alone.sqlite"))
        assert alone["organizations"] == before["organizations"] - 1

        out = tmp_path / "out" / "awardwatch.sqlite.gz"
        ok, message, sizes = nightly.pack(db, out)
    finally:
        writer.close()
    assert ok, message
    assert f"{len(secondary)} secondary indexes" in message and "in 1 part of at most 250 MiB" in message
    assert sizes["copy"] < sizes["db"] + sizes["wal"] and 0 < sizes["gz"] < sizes["copy"] and sizes["parts"] == 1
    # The whole gzip, one part and the manifest; the working copy is gone.
    assert sorted(p.name for p in out.parent.iterdir()) == [
        "awardwatch.sqlite.gz", "awardwatch.sqlite.gz.000", "awardwatch.sqlite.gz.parts"]
    assert joined(out.parent, out.name) == out.read_bytes()

    restored = gunzip_to(out, tmp_path / "restored.sqlite")
    packed_secondary, packed_automatic = indexes_of(restored)
    assert packed_secondary == set() and packed_automatic == automatic
    conn = sqlite3.connect(str(restored))
    assert [r[0] for r in conn.execute("PRAGMA quick_check")] == ["ok"]
    conn.close()
    assert counts_of(restored) == before
    # The pipeline's first open re-applies schema.sql, which builds every index again.
    connect(restored).close()
    assert indexes_of(restored) == (secondary, automatic)
    assert counts_of(restored) == before


def test_pack_and_restore_round_trip_in_several_parts(tmp_path):
    db = tmp_path / "awardwatch.sqlite"
    seed_for_pack(db, n=200)
    before = counts_of(db)
    out = tmp_path / "out" / "awardwatch.sqlite.gz"
    assert nightly.main(["pack", "--db", str(db), "--out", str(out), "--part-mib", "0.005"]) == 0
    parts = sorted(out.parent.glob("awardwatch.sqlite.gz.[0-9][0-9][0-9]"))
    assert len(parts) >= 3 and all(p.stat().st_size <= int(0.005 * 1024 * 1024) for p in parts)
    # The workflow's restore folder: every part and the manifest, each with its exit code.
    folder = tmp_path / "restore"
    folder.mkdir()
    for p in [*parts, out.parent / "awardwatch.sqlite.gz.parts"]:
        download(folder, p.name, body=p.read_bytes())
    download(folder, nightly.PREVIOUS + nightly.PARTS_SUFFIX, exit_code=1, log=MISSING)
    download(folder, nightly.PREVIOUS, exit_code=1, log=MISSING)
    target = tmp_path / "restored.sqlite"
    ok, source, _, counts = nightly.restore(folder, target)
    assert (ok, source) == (True, "backup") and counts["organizations"] == 200
    connect(target).close()
    assert counts_of(target) == before

    # The save step re-splits the restored set under the previous name.
    prev = tmp_path / "prev"
    assert nightly.main(["prev-set", "--dir", str(folder), "--out-dir", str(prev), "--part-mib", "0.005"]) == 0
    assert joined(prev, nightly.PREVIOUS) == out.read_bytes()
    assert all(nightly.NIGHTLY_PART_RE.match(p.name) for p in prev.glob("*.[0-9][0-9][0-9]"))
    assert nightly.main(["prev-set", "--dir", str(tmp_path / "empty"), "--out-dir", str(prev)]) == 1

    # The weekly snapshot's set, under its own name.
    weekly = tmp_path / "weekly"
    assert nightly.main(["split", "--src", str(out), "--base", "db-slot-3.sqlite.gz", "--out-dir", str(weekly),
                         "--part-mib", "0.005"]) == 0
    assert joined(weekly, "db-slot-3.sqlite.gz") == out.read_bytes()


def test_pack_stops_on_a_missing_damaged_or_failing_database(tmp_path, monkeypatch):
    out = tmp_path / "out" / "awardwatch.sqlite.gz"
    ok, message, _ = nightly.pack(tmp_path / "nope.sqlite", out)
    assert not ok and "missing or empty" in message
    # The pack never creates a database where there was none.
    assert not (tmp_path / "nope.sqlite").exists() and not out.exists()

    bad = tmp_path / "bad.sqlite"
    bad.write_bytes(b"SQLite format 3\x00" + b"\x00" * 50 + b"garbage" * 500)
    ok, message, _ = nightly.pack(bad, out)
    assert not ok and "could not be packed" in message and not out.exists()
    assert nightly.main(["pack", "--db", str(bad), "--out", str(out)]) == 1

    # Anything but "ok" from the copy's check stops the pack.
    db = tmp_path / "awardwatch.sqlite"
    seed_for_pack(db, n=10)
    real = sqlite3.connect

    class Checked:
        def __init__(self, conn):
            self.conn = conn

        def execute(self, sql, *args):
            if sql.startswith("PRAGMA quick_check"):
                return iter([("*** in database main *** Page 7: btreeInitPage() returns error code 11",)])
            return self.conn.execute(sql, *args)

        def __getattr__(self, name):
            return getattr(self.conn, name)

    monkeypatch.setattr(nightly.sqlite3, "connect", lambda *a, **k: Checked(real(*a, **k)))
    ok, message, _ = nightly.pack(db, out)
    assert not ok and "failed its integrity check" in message and "btreeInitPage" in message
    assert list(out.parent.iterdir()) == []


BUNDLE = "static.tar.gz"


def split_bundle(tmp_path, size=20_000):
    """A stand-in for static.tar.gz, split by the command the save step runs
    (parts of 0.005 MiB, so four of them), in the folder the site-only deploy
    downloads the set into."""
    src = tmp_path / BUNDLE
    src.write_bytes(b"".join(hashlib.sha256(str(i).encode()).digest() for i in range(size // 32 + 1))[:size])
    work = tmp_path / "work"
    assert nightly.main(["split", "--src", str(src), "--base", BUNDLE, "--out-dir", str(work), "--part-mib", "0.005"]) == 0
    return src, work


def join_bundle(work, out=None):
    out = out or work / BUNDLE
    return nightly.main(["join", "--dir", str(work), "--base", BUNDLE, "--out", str(out)]), out


def test_split_then_join_reproduces_the_bundle_byte_for_byte(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="awardwatch_pipeline.nightly")
    src, work = split_bundle(tmp_path)
    assert sorted(p.name for p in work.iterdir()) == [f"{BUNDLE}.{n:03d}" for n in range(4)] + [f"{BUNDLE}.parts"]
    code, out = join_bundle(work)
    assert code == 0
    assert out.read_bytes() == src.read_bytes()
    assert f"join: 4 part(s) of {BUNDLE} joined into {out}" in caplog.text
    # Nothing is left beside it but the set it came from.
    assert sorted(p.name for p in work.iterdir()) == [BUNDLE] + [f"{BUNDLE}.{n:03d}" for n in range(4)] + [f"{BUNDLE}.parts"]
    # A folder that does not exist yet is made for the joined file.
    code, elsewhere = join_bundle(work, tmp_path / "unpack" / BUNDLE)
    assert code == 0 and elsewhere.read_bytes() == src.read_bytes()


def test_join_refuses_a_tampered_part_and_leaves_nothing(tmp_path, caplog):
    _, work = split_bundle(tmp_path)
    part = work / f"{BUNDLE}.002"
    data = bytearray(part.read_bytes())
    data[-1] ^= 0xFF
    part.write_bytes(bytes(data))
    # A file already at --out (an earlier try) must not survive a failed join.
    (work / BUNDLE).write_bytes(b"left from an earlier try")
    code, out = join_bundle(work)
    assert code == 1
    assert f"join: {BUNDLE}.002 does not match its manifest (an upload stopped part way?)" in caplog.text
    assert not out.exists() and not (work / f"{BUNDLE}.joining").exists()


def test_join_fails_when_a_listed_part_is_missing(tmp_path, caplog):
    _, work = split_bundle(tmp_path)
    (work / f"{BUNDLE}.003").unlink()
    code, out = join_bundle(work)
    assert code == 1
    assert f"join: {BUNDLE}.003 is missing" in caplog.text
    assert not out.exists() and not (work / f"{BUNDLE}.joining").exists()


@pytest.mark.parametrize("manifest, reason", [
    (None, "static.tar.gz.parts is missing"),
    (f"{'0' * 64}  ../../etc/passwd\n", "static.tar.gz.parts names '../../etc/passwd' where static.tar.gz.000 belongs"),
    (f"{'0' * 64}  {BUNDLE}.001\n", "static.tar.gz.parts names 'static.tar.gz.001' where static.tar.gz.000 belongs"),
    ("not a manifest\n", "static.tar.gz.parts has a line that does not read"),
    ("", "static.tar.gz.parts lists no part"),
])
def test_join_fails_when_the_manifest_is_missing_or_does_not_read(tmp_path, caplog, manifest, reason):
    _, work = split_bundle(tmp_path)
    if manifest is None:
        (work / f"{BUNDLE}.parts").unlink()
    else:
        (work / f"{BUNDLE}.parts").write_text(manifest, encoding="utf-8")
    code, out = join_bundle(work)
    assert code == 1 and reason in caplog.text
    assert not out.exists()


# -- the workflow's text ------------------------------------------------------

WORKFLOW = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "nightly.yml"


def step(text: str, name: str) -> str:
    return text.split(f"- name: {name}", 1)[1].split("\n      - ", 1)[0]


def test_the_workflow_carries_the_project_identity_and_no_other_site():
    text = WORKFLOW.read_text(encoding="utf-8")
    record = step(text, "Record the run so the schedule stays enabled")
    assert 'git config user.name "Award Watch"' in record and 'git config user.email "ops@awardwatch.invalid"' in record
    assert 'TZ=UTC git commit -m "refresh: $(date -u +%Y-%m-%d)"' in record
    assert text.count("${AWARDWATCH_SITE_URL:-https://awardwatch.ca}") == 2
    # No social posting or deposit steps, no mirror of source files.
    for gone in ("bsky", "bluesky", "zenodo", "x_post", "x_api", "mirror", chr(0x2014)):
        assert gone not in text.lower(), gone


def test_the_workflow_syncs_the_search_database_before_the_deploy_and_never_holds_it_back():
    from awardwatch_pipeline import search_db

    text = WORKFLOW.read_text(encoding="utf-8")
    names = [line.strip()[len("- name: "):] for line in text.splitlines() if line.strip().startswith("- name: ")]
    at = names.index("Sync the search database")
    # The records database's sync follows it, in the same shape (test_records_db.py).
    assert names[at - 1] == "Check the database and the export" and names[at + 1] == "Sync the records database"
    assert names[at + 2] == "Bundle the static data for the site"
    assert at < names.index("Deploy the Worker with the new data as assets") < names.index("Save the database to R2")
    sync = step(text, "Sync the search database")
    assert "id: search" in sync and "continue-on-error: true" in sync and "timeout-minutes: 60" in sync
    assert "steps.verify.outputs.export_ok == 'true' && steps.verify.outputs.db_ok == 'true'" in sync
    # In this order: plan, schema, every batch in batches.txt, the counts, the check, the ledger.
    order = [
        "awardwatch_pipeline search-sync --db ../data/awardwatch.sqlite --static ../data/out/static --out \"$out\"",
        '"$WRANGLER" d1 execute awardwatch-search --remote --yes --file ../pipeline/search_schema.sql',
        'for batch in $(cat "$out/batches.txt"); do',
        '"$WRANGLER" d1 execute awardwatch-search --remote --yes --file "$out/$batch"',
        f'"$WRANGLER" d1 execute awardwatch-search --remote --json --command "{search_db.COUNT_SQL}" > "$out/count.json"',
        'search-check --db ../data/awardwatch.sqlite --manifest "$out/manifest.json" --counts "$out/count.json"',
        'search-synced --db ../data/awardwatch.sqlite --manifest "$out/manifest.json"',
    ]
    places = [sync.index(line) for line in order]
    assert places == sorted(places)
    # The deploy and the steps before it never wait on the sync.
    for name in ("Bundle the static data for the site", "Deploy the Worker with the new data as assets",
                 "Save the database to R2"):
        assert "steps.search." not in step(text, name), name
    # The run status and the record read its outcome.
    assert "--search-outcome data/out/search/last_outcome.txt" in step(text, "Write the run status")
    assert 'echo "Search database: $(cat data/out/search/last_outcome.txt)"' in step(
        text, "Record the run so the schedule stays enabled")
    # The binding the site reads is the database the step writes.
    wrangler = (WORKFLOW.parents[2] / "site" / "wrangler.jsonc").read_text(encoding="utf-8")
    assert '"binding": "SEARCH"' in wrangler and '"database_name": "awardwatch-search"' in wrangler


def test_the_workflow_moves_the_backup_in_parts():
    text = WORKFLOW.read_text(encoding="utf-8")
    restore = step(text, "Restore the database from R2")
    # The part names a manifest may lead the restore to are the nightly sets' only.
    assert r"grep -E '^awardwatch\.sqlite(\.prev)?\.gz\.[0-9]{3}$'" in restore
    assert "fetch_set awardwatch.sqlite.gz\n" in restore and "fetch_set awardwatch.sqlite.prev.gz\n" in restore
    save = step(text, "Save the database to R2")
    assert "nightly pack --db data/awardwatch.sqlite --out data/out/awardwatch.sqlite.gz" in save
    assert "nightly prev-set --dir data/restore --out-dir data/out/prev" in save
    # Parts first, the manifest last, the previous set before the new one.
    put_set = save.split("put_set() {", 1)[1].split("\n          }", 1)[0]
    assert put_set.index('put "$BUCKET/$part"') < put_set.index('put "$BUCKET/$base.parts"')
    assert save.index("put_set data/out/prev awardwatch.sqlite.prev.gz") < save.index("put_set data/out awardwatch.sqlite.gz")
    weekly = step(text, "Weekly snapshot (Sundays UTC, kept eight weeks)")
    assert "nightly split --src ../data/out/awardwatch.sqlite.gz" in weekly and "d1 export award-watch" in weekly


def test_the_workflow_saves_the_bundle_in_parts():
    text = WORKFLOW.read_text(encoding="utf-8")
    save = step(text, "Save the public files to R2")
    split = "nightly split --src data/out/static.tar.gz --base static.tar.gz --out-dir data/out/bundle"
    assert split in save
    # The parts in the manifest's order, then the manifest, in one loop that a
    # failed upload ends, so the manifest never goes up without all its parts.
    loop = "for name in $(awk '{print $2}' data/out/bundle/static.tar.gz.parts) static.tar.gz.parts; do"
    assert loop in save
    body = save.split(loop, 1)[1].split("\n            done", 1)[0]
    assert 'put "$BUCKET/$name" "data/out/bundle/$name"' in body
    assert 'failed="$failed $name"' in body and "break" in body
    assert save.index(split) < save.index(loop) < save.index('put "$BUCKET/downloads/')
    # The whole archive is never uploaded as one object (Wrangler refuses it).
    assert '"$BUCKET/static.tar.gz"' not in text


def test_the_workflow_counts_the_alert_sign_ups_and_never_fails_on_them():
    text = WORKFLOW.read_text(encoding="utf-8")
    count = step(text, "Count the alert sign-ups")
    # The landing page's Ultra card rows (kind ultra) wait for one message and are not alert sign-ups.
    query = ('"$WRANGLER" d1 execute award-watch --remote --json --command '
             '"SELECT COUNT(*) AS n, SUM(unsubscribed_at IS NULL) AS live FROM interest WHERE kind <> \'ultra\'"')
    assert query in count
    # Two numbers leave D1 and nothing else: no column of an address or a filter is named.
    assert "email" not in count and "params" not in count and "label" not in count
    assert "continue-on-error: true" in count and "if: ${{ !cancelled() }}" in count
    assert "working-directory: site" in count and 'mv "$out/answer.json" "$out/count.json"' in count
    # After the audience roll-up, before the monthly report that reads it.
    names = [line.strip()[len("- name: "):] for line in text.splitlines() if line.strip().startswith("- name: ")]
    at = names.index("Count the alert sign-ups")
    assert names[at - 1] == "Roll up the audience counts (only when CLOUDFLARE_ANALYTICS_TOKEN is set)"
    assert at < names.index("Write the monthly audience report (the first run of a month)") < names.index("Write the run status")
    assert "--interest data/out/interest/count.json" in step(text, "Write the run status")
    assert "--interest data/out/interest/count.json" in step(text, "Write the monthly audience report (the first run of a month)")
    # The weekly D1 export takes the whole forms database, the interest table with it.
    assert '"$WRANGLER" d1 export award-watch --remote --output ../data/out/d1.sql' in step(
        text, "Weekly snapshot (Sundays UTC, kept eight weeks)")


def test_the_review_files_go_to_the_private_prefix_and_nowhere_else():
    text = WORKFLOW.read_text(encoding="utf-8")
    code = [line for line in text.splitlines() if not line.lstrip().startswith("#")]
    mentions = [line.strip() for line in code if "review" in line and "views-report" not in line]
    assert mentions == [
        "- name: Save the review files to R2 (private)",
        "id: review",
        "for f in data/out/review/*.txt; do",
        '"$WRANGLER" r2 object put --remote "$BUCKET/review/$(basename "$f")" --file "$f" > /dev/null',
        # The organization merges list: the 1st and the 16th only, under its data date (the object org-review
        # prints is review/organization-merges-<date>.txt, ORG_REVIEW_OBJECT).
        "- name: Save the semi-monthly organization review to R2 (private)",
        "id: org_review",
        "object=$(python -m awardwatch_pipeline.nightly org-review --db data/awardwatch.sqlite \\",
        "--review data/out/review/organization-merges.txt --out-dir data/out/org_review)",
        '"$WRANGLER" r2 object put --remote "$BUCKET/$object" --file data/out/review/organization-merges.txt > /dev/null',
        'echo "saved" > data/out/org_review/last_outcome.txt',
        "--org-review-outcome data/out/org_review/last_outcome.txt --org-review-summary data/out/org_review/summary.json \\",
    ]
    # The nightly loop leaves the merges list to the semi-monthly step.
    assert '[ "$(basename "$f")" = "organization-merges.txt" ] && continue' in step(
        text, "Save the review files to R2 (private)")
    assert nightly.ORG_REVIEW_OBJECT.startswith("review/")
    # The bundle is the static folder alone.
    assert "tar -czf data/out/static.tar.gz -C data/out static" in step(text, "Bundle the static data for the site")


# -- the semi-monthly organization review (operator ruling of 2026-11-07) ------------------------------


def test_the_organization_review_is_due_on_the_1st_and_the_16th_only():
    from awardwatch_pipeline import merges

    due = [day for day in range(1, 32) if nightly.org_review_due(f"2026-12-{day:02d}")]
    assert due == [1, 16]
    assert nightly.org_review_due("2027-01-01") and nightly.org_review_due("2026-02-16T12:30:00Z")
    for day in ("2026-11-15", "2026-11-17", "2026-11-30", "", "not a date", "2026-13-01"):
        assert not nightly.org_review_due(day), day
    # The names nightly writes out (it loads only the standard library) are merges' own.
    assert (nightly.ORG_REVIEW_FILE, nightly.ORG_REVIEW_SUMMARY) == (merges.REVIEW_FILE, merges.SUMMARY_FILE)


def org_review_world(tmp_path, data_date, *, summary=True, review=True):
    db = tmp_path / "awardwatch.sqlite"
    make_db(db)
    conn = connect(db)
    conn.execute("INSERT INTO meta (key, value) VALUES ('data_as_of', ?)", (data_date,))
    conn.commit()
    conn.close()
    folder = tmp_path / "review"
    folder.mkdir()
    if review:
        (folder / "organization-merges.txt").write_text("# Organization merges\n", encoding="utf-8")
    if summary:
        (folder / "organization-merges.json").write_text(json.dumps({
            "run": "2026-11-16T12:40:00Z", "spelling_mode": "on", "spelling_groups": 12, "spelling_joined": 14,
            "merged": 30, "listed": True,
            "candidates": {"operating": 3, "former": 1, "place": 2, "short": 5, "typo": 4},
            "registry": {"pairs": 29, "same": 6, "different": 2, "unknown": 21, "different_merged": 1,
                         "orgbook_searched": 150, "orgbook_failed": 0}}), encoding="utf-8")
    return db, folder / "organization-merges.txt", tmp_path / "org_review"


def test_the_organization_review_goes_to_r2_under_its_data_date_and_the_email_carries_its_counts(tmp_path, capsys):
    db, review, out = org_review_world(tmp_path, "2026-11-16")
    assert nightly.main(["org-review", "--db", str(db), "--review", str(review), "--out-dir", str(out)]) == 0
    # stdout is the object name alone, which the workflow's upload reads.
    assert capsys.readouterr().out == "review/organization-merges-2026-11-16.txt\n"
    assert (out / "last_outcome.txt").read_text(encoding="utf-8").strip() == "failed"  # until the upload says saved
    record = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    assert (record["data_date"], record["due"], record["object"]) == (
        "2026-11-16", True, "review/organization-merges-2026-11-16.txt")
    (out / "last_outcome.txt").write_text("saved\n", encoding="utf-8")
    status_file = tmp_path / "status.json"
    assert nightly.main(["status", "--db", str(db), "--org-review-outcome", str(out / "last_outcome.txt"),
                         "--org-review-summary", str(out / "summary.json"), "--out", str(status_file)]) == 0
    status = json.loads(status_file.read_text(encoding="utf-8"))
    assert status["organization_review"] == "saved"
    [line] = [n for n in status["notices"] if n["source"] == "organization_review"]
    assert line["detail"] == (
        "semi-monthly review of 2026-11-16: 12 spelling groups merged (14 organizations joining another); "
        "candidates for the seed: operating 3, former 1, place 2, short 5, typo 4; registry check of 29 pairs: "
        "6 same record, 2 different records (1 in a merged group), 21 unknown; 150 OrgBook searches; "
        "saved to R2 as review/organization-merges-2026-11-16.txt")
    # Information, never an item needing attention, and the run stays ok.
    clean = nightly.run_status(db, "2000-01-01T00:00:00Z", {"problems": []}, {"deploy": "success"},
                               org_review="saved", org_review_record=record)
    assert clean["ok"] is True and resilience.attention_items(clean) == []
    assert [n["source"] for n in clean["notices"]] == ["organization_review"]
    # An upload that did not work says so, with the counts.
    failed = nightly.run_status(db, None, None, {}, org_review="failed", org_review_record=record)
    [line] = [n for n in failed["notices"] if n["source"] == "organization_review"]
    assert line["detail"].startswith("the semi-monthly review of 2026-11-16 was not saved to R2 as "
                                     "review/organization-merges-2026-11-16.txt; 12 spelling groups merged")


def test_other_nights_keep_the_organization_review_on_the_runner_and_add_no_line(tmp_path, capsys):
    db, review, out = org_review_world(tmp_path, "2026-11-17")
    assert nightly.main(["org-review", "--db", str(db), "--review", str(review), "--out-dir", str(out)]) == 0
    assert capsys.readouterr().out == ""
    assert (out / "last_outcome.txt").read_text(encoding="utf-8").strip() == "not due"
    record = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    for outcome in ("not due", None):
        status = nightly.run_status(db, None, None, {}, org_review=outcome, org_review_record=record)
        assert not [n for n in status["notices"] if n["source"] == "organization_review"]
    assert nightly.run_status(db, None, None, {})["organization_review"] == "not run"


def test_a_due_night_without_a_review_file_says_why_and_uploads_nothing(tmp_path, capsys):
    db, review, out = org_review_world(tmp_path, "2026-12-01", review=False, summary=False)
    assert nightly.main(["org-review", "--db", str(db), "--review", str(review), "--out-dir", str(out)]) == 0
    assert capsys.readouterr().out == ""
    record = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    status = nightly.run_status(db, None, None, {}, org_review="no file", org_review_record=record)
    [line] = [n for n in status["notices"] if n["source"] == "organization_review"]
    assert "is due, but the organizations stage wrote no review file" in line["detail"]
    # A quiet night (nothing to list) says that instead.
    quiet = {**record, "summary": {"listed": False, "spelling_mode": "on"}}
    status = nightly.run_status(db, None, None, {}, org_review="no file", org_review_record=quiet)
    assert "nothing to list tonight" in status["notices"][-1]["detail"]
    # The data date comes from the database; a database without one falls back to the date given.
    assert nightly.data_date_of(tmp_path / "missing.sqlite", date(2026, 11, 16)) == "2026-11-16"


# -- the same-day refresh's two nightly steps (docs/intraday.md) -------------------------------


def test_the_same_day_steps_land_in_the_status_and_a_failure_is_a_notice(tmp_path):
    db = tmp_path / "awardwatch.sqlite"
    make_db(db)
    quiet = nightly.run_status(db, "2000-01-01T00:00:00Z", {"problems": []}, {"deploy": "success"})
    assert quiet["intraday_lookup"] == "not run" and quiet["intraday_prune"] == "not run"
    assert quiet["notices"] == []
    ok = nightly.run_status(db, "2000-01-01T00:00:00Z", {"problems": []}, {"deploy": "success"},
                            intraday_lookup="saved", intraday_prune="pruned")
    assert (ok["intraday_lookup"], ok["intraday_prune"], ok["notices"]) == ("saved", "pruned", [])
    failed = nightly.run_status(db, "2000-01-01T00:00:00Z", {"problems": []}, {"deploy": "success"},
                                intraday_lookup="failed", intraday_prune="failed")
    assert failed["notices"] == [{"source": name, "detail": text} for name, text in nightly.INTRADAY_NOTICES.items()]
    # Information only: the run stays ok, nothing needs attention, and the notices say what happened.
    assert failed["ok"] is True and resilience.attention_items(failed) == []
    assert any(line.startswith("intraday_prune: the same-day notices") for line in resilience.notice_items(failed))
    # The command reads the outcome files the two steps write.
    lookup, prune = tmp_path / "lookup_outcome.txt", tmp_path / "prune_outcome.txt"
    lookup.write_text("saved\n", encoding="utf-8")
    prune.write_text("failed\n", encoding="utf-8")
    out = tmp_path / "status.json"
    assert nightly.main(["status", "--db", str(db), "--intraday-lookup-outcome", str(lookup),
                         "--intraday-prune-outcome", str(prune), "--out", str(out)]) == 0
    status = json.loads(out.read_text(encoding="utf-8"))
    assert status["intraday_lookup"] == "saved" and status["intraday_prune"] == "failed"
    assert [n["source"] for n in status["notices"]] == ["intraday_prune"]


def test_the_status_records_the_size_of_the_lookup_saved_tonight_and_only_that(tmp_path):
    db = tmp_path / "awardwatch.sqlite"
    make_db(db)

    def status(**kw):
        return nightly.run_status(db, "2000-01-01T00:00:00Z", {"problems": []}, {"deploy": "success"}, **kw)

    # The integer sits beside the outcome string, which is unchanged.
    saved = status(intraday_lookup="saved", intraday_lookup_bytes=58773)
    assert (saved["intraday_lookup"], saved["intraday_lookup_bytes"]) == ("saved", 58773)
    # No object saved tonight, no size: R2's lookup is an older one whose size this run did not see.
    for outcome in ("failed", None):
        assert status(intraday_lookup=outcome, intraday_lookup_bytes=58773)["intraday_lookup_bytes"] is None, outcome
    for odd in (None, -1, True):
        assert status(intraday_lookup="saved", intraday_lookup_bytes=odd)["intraday_lookup_bytes"] is None, odd
    # The size never makes a notice or an item needing attention; the site's daily check owns the bound.
    big = status(intraday_lookup="saved", intraday_lookup_bytes=5_000_000)
    assert big["notices"] == [] and big["ok"] is True and resilience.attention_items(big) == []
    # The command reads the file the step writes with `wc -c`.
    outcome, size = tmp_path / "lookup_outcome.txt", tmp_path / "lookup_bytes.txt"
    outcome.write_text("saved\n", encoding="utf-8")
    out = tmp_path / "status.json"
    for written, want in (("58773\n", 58773), ("  58773\n", 58773), ("", None), ("58,773", None), ("-5", None),
                          ("5.0", None), ("٥", None)):
        size.write_text(written, encoding="utf-8")
        assert nightly.main(["status", "--db", str(db), "--intraday-lookup-outcome", str(outcome),
                             "--intraday-lookup-bytes", str(size), "--out", str(out)]) == 0
        assert json.loads(out.read_text(encoding="utf-8"))["intraday_lookup_bytes"] == want, written
    assert nightly.read_byte_count(str(tmp_path / "missing.txt")) is None
    assert nightly.read_byte_count(None) is None


def test_the_workflow_saves_the_lookup_after_a_good_deploy_and_prunes_every_night():
    from awardwatch_pipeline import intraday

    text = WORKFLOW.read_text(encoding="utf-8")
    names = [line.strip()[len("- name: "):] for line in text.splitlines() if line.strip().startswith("- name: ")]
    lookup_at = names.index("Save the buyer lookup for the same-day refresh")
    prune_at = names.index("Prune the same-day notices")
    # After the search sync and the deploy (the lookup names the buyers the live site has pages for),
    # before the run status that records both outcomes.
    assert names.index("Sync the search database") < names.index("Deploy the Worker with the new data as assets")
    assert names.index("Free the deploy copy of the export") < lookup_at < prune_at < names.index("Write the run status")
    lookup = step(text, "Save the buyer lookup for the same-day refresh")
    assert "id: intraday_lookup" in lookup and "continue-on-error: true" in lookup
    assert "steps.deploy.outcome == 'success' && steps.smoke.outputs.verdict != 'broken'" in lookup
    assert ("python -m awardwatch_pipeline.intraday lookup --db data/awardwatch.sqlite --static data/out/static "
            '--out "$out/lookup.json.gz"') in lookup
    assert f'"$WRANGLER" r2 object put --remote "$BUCKET/{intraday.LOOKUP_KEY}" --file "$out/lookup.json.gz"' in lookup
    # "failed" first, "saved" only once the file is in R2, then its size recorded and printed (only a saved
    # object has one: the status keeps the size beside "saved" alone).
    size = 'wc -c < "$out/lookup.json.gz" > "$out/lookup_bytes.txt"'
    assert lookup.index('echo "failed" > "$out/lookup_outcome.txt"') < lookup.index("r2 object put") \
        < lookup.index('echo "saved" > "$out/lookup_outcome.txt"') < lookup.index(size)
    assert lookup.index(size) < lookup.index('echo "buyer lookup saved to R2: $(cat "$out/lookup_bytes.txt") bytes"')
    prune = step(text, "Prune the same-day notices")
    assert "id: intraday_prune" in prune and "continue-on-error: true" in prune and "if: ${{ !cancelled() }}" in prune
    assert "working-directory: site" in prune
    order = [
        'echo "failed" > "$out/prune_outcome.txt"',
        'python -m awardwatch_pipeline.intraday prune --out "$out/prune.sql"',
        '"$WRANGLER" d1 execute awardwatch-search --remote --yes --file "$out/prune.sql"',
        'echo "pruned" > "$out/prune_outcome.txt"',
    ]
    places = [prune.index(line) for line in order]
    assert places == sorted(places)
    # The run status reads both outcomes; the steps up to the deploy never wait on them.
    status = step(text, "Write the run status")
    assert "--intraday-lookup-outcome data/out/intraday/lookup_outcome.txt" in status
    assert "--intraday-lookup-bytes data/out/intraday/lookup_bytes.txt" in status
    assert "--intraday-prune-outcome data/out/intraday/prune_outcome.txt" in status
    for name in ("Bundle the static data for the site", "Deploy the Worker with the new data as assets",
                 "Save the database to R2"):
        assert "steps.intraday_" not in step(text, name), name
    # The nightly never applies the intraday schema: the operator does, once (docs/intraday.md).
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    assert "intraday_schema.sql" not in code


# -- the nightly link sample (link_sample.py, docs/link-sampling.md) ---------------------------


def broken_links(n, first=True):
    return [{"kind": "award", "ref": f"cb-{i}", "url": f"https://canadabuys.canada.ca/en/tender-opportunities/award-notice/cb-{i}",
             "status": 404 if i % 2 else 410, "first": first} for i in range(n)]


def gone_row(db, kind, ref, found_at):
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO links_gone (kind, record_ref, url, status, found_at, data_date) VALUES (?, ?, ?, 404, ?, ?)",
                 (kind, ref, f"https://canadabuys.canada.ca/en/tender-opportunities/award-notice/{ref}", found_at,
                  found_at[:10]))
    conn.commit()
    conn.close()


def test_the_link_sample_lands_in_the_status_and_a_gone_record_is_named_once_without_its_address(tmp_path):
    db = tmp_path / "awardwatch.sqlite"
    make_db(db)
    noon = datetime(2026, 12, 5, 12, 50, tzinfo=timezone.utc)

    def status(now=noon, **kw):
        return nightly.run_status(db, "2000-01-01T00:00:00Z", {"problems": []}, {"deploy": "success"}, now, **kw)

    quiet = status()
    assert (quiet["link_sample"], quiet["link_sample_broken"], quiet["link_sample_gone"], quiet["link_sample_hosts"],
            quiet["notices"]) == ("not run", [], [], {}, [])
    clean = status(link_sample="checked 40, 0 broken", link_sample_broken=[])
    assert clean["link_sample"] == "checked 40, 0 broken" and clean["notices"] == []
    assert resilience.attention_items(clean) == []
    # Twelve records found gone since the 06:00 check (the first at 06:00 itself), one just before it.
    gone_row(db, "award", "cb-old", "2026-12-05T05:59:59Z")
    gone_row(db, "award", "cb-0", "2026-12-05T06:00:00Z")
    for i in range(1, 12):
        gone_row(db, "award", f"cb-{i}", f"2026-12-05T12:{i:02d}:00Z")
    found = status(link_sample="checked 40, 12 broken", link_sample_broken=broken_links(12),
                   link_sample_hosts={"award canadabuys.canada.ca": {"answered": 20, "broken": 12},
                                      "grant search.open.canada.ca": {"answered": 3, "broken": 0}})
    assert found["ok"] is True and len(found["link_sample_broken"]) == 12
    assert found["link_sample_gone"] == [{"kind": "award", "ref": f"cb-{i}"} for i in range(12)]
    [notice] = found["notices"]
    assert notice["source"] == "link_sample"
    assert notice["detail"] == nightly.LINK_GONE_NOTICE.format(
        named="; ".join(f"award cb-{i}" for i in range(10)) + "; and 2 more in status.json (link_sample_gone)")
    assert "https://" not in notice["detail"] and "cb-10" not in notice["detail"] and "cb-old" not in notice["detail"]
    assert resilience.attention_items(found) == []
    # A later run before the next check names them again, whatever it drew and with no sample at all: the check
    # reads the last status written, whichever run wrote it (a retry, or a run by hand past midnight).
    late = status(now=datetime(2026, 12, 6, 0, 23, tzinfo=timezone.utc), link_sample="not run")
    assert [n["detail"] for n in late["notices"]] == [notice["detail"]]
    # After the check: in its email already, named nowhere.
    after = status(now=datetime(2026, 12, 6, 12, 50, tzinfo=timezone.utc), link_sample="checked 40, 2 broken",
                   link_sample_broken=broken_links(2, first=False))
    assert after["link_sample_gone"] == [] and after["notices"] == [] and resilience.attention_items(after) == []
    assert nightly.check_window_start(datetime(2026, 12, 6, 5, 59, tzinfo=timezone.utc)) == \
        datetime(2026, 12, 5, 6, 0, tzinfo=timezone.utc)
    assert nightly.check_window_start(datetime(2026, 12, 6, 6, 0, tzinfo=timezone.utc)) == \
        datetime(2026, 12, 6, 6, 0, tzinfo=timezone.utc)
    # The pipeline's hour is the Worker's cron.
    watchdog = (Path(__file__).resolve().parents[2] / "site" / "src" / "watchdog.ts").read_text(encoding="utf-8")
    assert f'WATCHDOG_CRON = "0 {config.DAILY_CHECK_HOUR_UTC} * * *";' in watchdog
    # One record found in both languages is one name.
    assert nightly.gone_notice([{"kind": "award", "ref": "cb-0"}] * 2) == nightly.LINK_GONE_NOTICE.format(named="award cb-0")
    # A sample that did not finish is a notice and nothing more.
    failed = status(now=datetime(2026, 12, 6, 12, 50, tzinfo=timezone.utc), link_sample="failed")
    assert failed["notices"] == [{"source": "link_sample", "detail": nightly.LINK_FAILED_NOTICE}]
    assert failed["ok"] is True and resilience.attention_items(failed) == []
    # Never more than one line for the email, and never more links than the status keeps.
    many = status(link_sample="failed", link_sample_broken=broken_links(nightly.BROKEN_KEPT + 5))
    assert len(many["notices"]) == 1 and many["notices"][0]["detail"].startswith("no longer found at the source")
    assert len(many["link_sample_broken"]) == nightly.BROKEN_KEPT
    # No database, or one without the table: nothing named, and no fault.
    bare = tmp_path / "bare.sqlite"
    sqlite3.connect(bare).close()
    assert nightly.gone_since_check(tmp_path / "missing.sqlite", noon) == [] and nightly.gone_since_check(bare, noon) == []
    # The command reads the two files the step writes (a database with no record gone, so the clock does not matter).
    fresh = tmp_path / "fresh.sqlite"
    make_db(fresh)
    outcome, broken = tmp_path / "last_outcome.txt", tmp_path / "broken.json"
    outcome.write_text("checked 40, 1 broken\n", encoding="utf-8")
    hosts = {"award canadabuys.canada.ca": {"answered": 4, "broken": 1}}
    broken.write_text(json.dumps({"data_date": "2026-11-04", "checked": 40, "broken": broken_links(1), "by_host": hosts}),
                      encoding="utf-8")
    out = tmp_path / "status.json"
    assert nightly.main(["status", "--db", str(fresh), "--link-sample-outcome", str(outcome),
                         "--link-sample-broken", str(broken), "--out", str(out)]) == 0
    written = json.loads(out.read_text(encoding="utf-8"))
    assert written["link_sample"] == "checked 40, 1 broken" and written["link_sample_broken"] == broken_links(1)
    assert (written["link_sample_hosts"], written["link_sample_gone"]) == (hosts, [])
    assert [n["source"] for n in written["notices"]] == []


def test_the_status_keeps_only_well_formed_counts_by_kind_and_host():
    assert nightly.link_hosts(None) == {} and nightly.link_hosts([1]) == {}
    assert nightly.link_hosts({
        "tender canadabuys.canada.ca": {"answered": 4, "broken": 2}, "award x": {"answered": 2, "broken": 3},
        "grant x": {"answered": True, "broken": 0}, "contract x": {"answered": "7", "broken": 0}, "": {"answered": 1, "broken": 0},
        "x" * 101: {"answered": 1, "broken": 0}, "lobbying x": [1, 0], "portal x": {"answered": 4, "broken": -1}}) == {
        "tender canadabuys.canada.ca": {"answered": 4, "broken": 2}}


def test_the_status_takes_only_well_formed_broken_links(tmp_path):
    good = broken_links(1)[0]
    path = tmp_path / "broken.json"
    odd = [
        "not an entry", {**good, "status": 500}, {**good, "status": True}, {**good, "status": "404"},
        {**good, "url": "http://canadabuys.canada.ca/x"}, {**good, "url": None}, {**good, "kind": 3},
        {k: v for k, v in good.items() if k != "ref"},
    ]
    path.write_text(json.dumps({"broken": [good, *odd]}), encoding="utf-8")
    assert nightly.read_broken_links(str(path)) == [good]
    # first is true only when written so: an older file or an odd value names nothing a second time.
    path.write_text(json.dumps({"broken": [{**good, "first": 1}, {k: v for k, v in good.items() if k != "first"}]}),
                    encoding="utf-8")
    assert [b["first"] for b in nightly.read_broken_links(str(path))] == [False, False]
    for body in ("{", "[]", '{"broken": {}}', '{"broken": null}'):
        path.write_text(body, encoding="utf-8")
        assert nightly.read_broken_links(str(path)) == [], body
    assert nightly.read_broken_links(str(tmp_path / "missing.json")) == []
    assert nightly.read_broken_links(None) == []


def test_the_workflow_samples_the_links_after_the_deploy_and_never_holds_the_run_back():
    from awardwatch_pipeline import link_sample

    text = WORKFLOW.read_text(encoding="utf-8")
    names = [line.strip()[len("- name: "):] for line in text.splitlines() if line.strip().startswith("- name: ")]
    at = names.index("Sample the outbound links")
    # After the deploy and the steps that follow it, before the database is saved (the checks travel in the
    # backup) and before the run status that records the outcome.
    assert names[at - 1] == "Tell IndexNow which pages changed" and names[at + 1] == "Save the database to R2"
    assert names.index("Deploy the Worker with the new data as assets") < at
    assert at < names.index("Write the run status") < names.index("Items needing attention")
    sample = step(text, "Sample the outbound links")
    assert "id: link_sample" in sample and "continue-on-error: true" in sample and "timeout-minutes: 10" in sample
    assert "if: ${{ !cancelled() && steps.verify.outputs.db_ok == 'true' }}" in sample
    order = [
        "out=data/out/links",
        'echo "failed" > "$out/last_outcome.txt"',
        f'python -m awardwatch_pipeline {link_sample.COMMAND} --db data/awardwatch.sqlite --out "$out"',
    ]
    places = [sample.index(line) for line in order]
    assert places == sorted(places)
    # The run status reads both files; no other step waits on this one.
    status = step(text, "Write the run status")
    assert f"--link-sample-outcome data/out/links/{link_sample.OUTCOME}" in status
    assert f"--link-sample-broken data/out/links/{link_sample.BROKEN_FILE}" in status
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    assert "steps.link_sample" not in code


def test_the_workflow_fetches_the_seed_copy_before_the_stages_and_never_uploads_it():
    from awardwatch_pipeline import config
    from awardwatch_pipeline.sources import lobbying

    text = WORKFLOW.read_text(encoding="utf-8")
    names = [line.strip()[len("- name: "):] for line in text.splitlines() if line.strip().startswith("- name: ")]
    at = names.index("Fetch the operator's seed copies")
    assert names[at - 1] == "Restore the database from R2" and names[at + 1] == "Run every stage"
    fetch = step(text, "Fetch the operator's seed copies")
    # A copy that cannot be fetched never stops the run.
    assert "continue-on-error: true" in fetch
    # The file the lobbying stage looks for, where it looks (config.SEEDS_DIR, which the tests point
    # elsewhere), from the bucket's seeds/ prefix, through a .part so a failed download leaves nothing
    # for the stage to read.
    assert 'SEEDS_DIR = DATA_DIR / "seeds"' in Path(config.__file__).read_text(encoding="utf-8")
    assert config.DATA_DIR.relative_to(config.REPO_ROOT).as_posix() == "data"
    assert f"f={lobbying.SPEC.file_name}\n" in fetch and "BUCKET: awardwatch-data" in text
    get = '"$WRANGLER" r2 object get --remote "$BUCKET/seeds/$f" --file "data/seeds/$f.part"'
    assert get in fetch and fetch.index(get) < fetch.index('mv "data/seeds/$f.part" "data/seeds/$f"')
    # No other step touches the copies: nothing uploads them, and the download cache is another folder.
    rest = text.replace(fetch, "")
    assert [line for line in rest.splitlines() if "seeds" in line and not line.lstrip().startswith("#")] == []
    assert text.count("path: data/raw/cache") == 2


# -- the tests rule: the night runs the commit that passes its tests ----------------------------


def jobs_of(text: str) -> dict[str, str]:
    """Each job's block under jobs:, by its key, in the file's order."""
    out: dict[str, list[str]] = {}
    name = None
    for line in text.split("\njobs:\n", 1)[1].splitlines():
        found = re.match(r"^  ([a-z_]+):$", line)
        if found:
            name = found.group(1)
            out[name] = []
        elif name:
            out[name].append(line)
    return {k: "\n".join(v) for k, v in out.items()}


def steps_of(job: str) -> list[str]:
    """A job's steps in order, each from the text after its "- "."""
    return job.split("\n    steps:\n", 1)[1].split("\n      - ")


def step_id(block: str) -> str | None:
    found = re.search(r"^        id: (\S+)$", block, re.M)
    return found.group(1) if found else None


def code(block: str) -> str:
    return "\n".join(line for line in block.splitlines() if not line.lstrip().startswith("#"))


# The four checks: the step's id, its folder and its command.
CHECKS = [("typecheck", "site", "npm run typecheck"), ("worker_suite", "site", "npm test"),
          ("mail_suite", "site", "npm run test:mail"), ("pipeline_suite", "pipeline", "pytest")]
MAIN = "a" * 40
LIVE = "b" * 40


def test_the_tests_job_runs_the_four_checks_then_decides():
    jobs = jobs_of(WORKFLOW.read_text(encoding="utf-8"))
    assert list(jobs) == ["gate", "tests", "refresh"]
    tests = jobs["tests"]
    head = tests.split("\n    steps:\n", 1)[0]
    for line in ("    needs: gate", "    if: ${{ !cancelled() && needs.gate.outputs.skip != 'true' }}",
                 "    timeout-minutes: 30", "    permissions:\n      contents: read"):
        assert f"\n{line}\n" in f"\n{head}\n", line
    # The workflow's group holds it: no group of its own, no wider permission.
    assert "concurrency" not in head and "write" not in head
    outputs = head.split("    outputs:\n", 1)[1].split("\n    env:\n", 1)[0].splitlines()
    assert outputs == ["      ref: ${{ steps.decide.outputs.ref }}",
                       "      verdict: ${{ steps.decide.outputs.verdict || 'blocked' }}",
                       "      failed: ${{ steps.decide.outputs.failed }}",
                       "      main: ${{ steps.decide.outputs.main }}"]
    steps = steps_of(tests)
    ids = [step_id(s) for s in steps]
    assert [i for i in ids if i] == [c[0] for c in CHECKS] + ["decide"]
    limits = 0
    for check, folder, run in CHECKS:
        lines = [line.strip() for line in steps[ids.index(check)].splitlines()]
        # Allowed to fail, so the decision always follows; one command on one line.
        assert "continue-on-error: true" in lines and f"working-directory: {folder}" in lines, check
        assert f"run: {run}" in lines and not any(line.startswith("if:") for line in lines), check
        limits += int(next(line for line in lines if line.startswith("timeout-minutes:")).split(":")[1])
    # Each check stops inside the job's limit, with room left for the installs and the decision.
    assert limits + 5 <= 30
    assert ids.index("decide") > max(ids.index(c[0]) for c in CHECKS)
    decide = steps[ids.index("decide")]
    assert "if: ${{ !cancelled() }}" in decide and "continue-on-error" not in decide
    for check, _, _ in CHECKS:
        assert f"${{{{ steps.{check}.outcome }}}}" in decide, check
    # The last step fails the job unless the verdict is one the refresh runs.
    stop = steps[-1]
    assert stop.startswith("name: Stop the night when no tested commit can run")
    assert ("if: ${{ !cancelled() && steps.decide.outputs.verdict != 'passed' "
            "&& steps.decide.outputs.verdict != 'fallback' }}") in stop
    assert '::error::' in stop and stop.rstrip().endswith("exit 1")


def test_the_check_key_reaches_only_the_smoke_test_and_only_from_its_secret():
    """resilience.CHECK_KEY_ENV: the header the zone's rule lets past its challenge. One env line, on the smoke step of
    the refresh job, from the repository secret of the same name; no other step and no other job sees it."""
    text = WORKFLOW.read_text(encoding="utf-8")
    line = f"{resilience.CHECK_KEY_ENV}: ${{{{ secrets.{resilience.CHECK_KEY_ENV} }}}}"
    assert [ln.strip() for ln in text.splitlines() if resilience.CHECK_KEY_ENV in ln] == [line]
    holders = [(job, step_id(block)) for job, body in jobs_of(text).items() if "\n    steps:\n" in body
               for block in steps_of(body) if resilience.CHECK_KEY_ENV in block]
    assert holders == [("refresh", "smoke")]
    smoke = next(block for block in steps_of(jobs_of(text)["refresh"]) if step_id(block) == "smoke")
    # The smoke test against the site's address (the key goes only to its own https host) and nothing that reads the env.
    assert 'python -m awardwatch_pipeline.nightly smoke --base-url "${AWARDWATCH_SITE_URL:-https://awardwatch.ca}"' in code(smoke)
    assert "env" not in code(smoke).split("run: |", 1)[1] and "printenv" not in code(smoke)
    assert "AWARDWATCH_SITE_URL: ${{ vars.SITE_URL }}" in jobs_of(text)["refresh"]


def test_the_cloudflare_token_reaches_only_the_step_that_reads_the_live_version():
    tests = jobs_of(WORKFLOW.read_text(encoding="utf-8"))["tests"]
    assert "secrets." not in tests.split("\n    steps:\n", 1)[0]
    holders = []
    for block in steps_of(tests):
        calls = '"$WRANGLER"' in block
        assert ("CLOUDFLARE_API_TOKEN: ${{ secrets.CLOUDFLARE_API_TOKEN }}" in block) == calls, block.splitlines()[0]
        if calls:
            holders.append(step_id(block))
        else:
            assert "secrets." not in block, block.splitlines()[0]
    assert holders == ["decide"]
    # Two reads and nothing else: the version carrying the traffic, then its annotations.
    calls = re.findall(r'"\$WRANGLER" (\S+ \S+)', code(steps_of(tests)[-2]))
    assert calls == ["deployments status", "versions view"]


def test_the_decision_runs_main_when_it_passed_else_the_live_commit_else_nothing():
    decide = code(steps_of(jobs_of(WORKFLOW.read_text(encoding="utf-8"))["tests"])[-2])
    order = [
        "main=$(git rev-parse HEAD 2> /dev/null || true)",
        'if [ "$TYPECHECK" != "success" ]; then failed="$failed,typecheck"; fi',
        'if [ "$PIPELINE_SUITE" != "success" ]; then failed="$failed,pipeline"; fi',
        'if [ -z "$failed" ] && [ -n "$main" ]; then',
        'echo "ref=$main" >> "$GITHUB_OUTPUT"',
        'echo "verdict=passed" >> "$GITHUB_OUTPUT"',
        '"$WRANGLER" deployments status --json > "$out/deployment.json"',
        'python -m awardwatch_pipeline.nightly live-version --file "$out/deployment.json" --out "$out/version.txt"',
        '"$WRANGLER" versions view "$(cat "$out/version.txt")" --json > "$out/version.json"',
        'live=$(python -m awardwatch_pipeline.nightly live-commit --file "$out/version.json" || true)',
        'if [ -n "$live" ] && git fetch --quiet --depth=1 origin "$live"; then',
        'echo "ref=$live" >> "$GITHUB_OUTPUT"',
        'echo "verdict=fallback" >> "$GITHUB_OUTPUT"',
        'echo "verdict=blocked" >> "$GITHUB_OUTPUT"',
    ]
    places = [decide.index(line) for line in order]
    assert places == sorted(places)
    # The names it writes are the ones the item needing attention names.
    assert re.findall(r'failed="\$failed,(\w+)"', decide) == list(resilience.TEST_CHECKS)
    # A ref is never written without its verdict after it, and no dispatcher or event text is read.
    assert decide.count('>> "$GITHUB_OUTPUT"') == 7
    assert "github.event" not in decide and "inputs." not in decide


def test_the_refresh_runs_the_chosen_commit_and_records_the_decision():
    text = WORKFLOW.read_text(encoding="utf-8")
    refresh = jobs_of(text)["refresh"]
    head = "\n" + refresh.split("\n    steps:\n", 1)[0] + "\n"
    assert "\n    needs: [gate, tests]\n" in head
    assert ("\n    if: ${{ !cancelled() && needs.gate.outputs.skip != 'true' "
            "&& needs.tests.outputs.verdict != 'blocked' }}\n") in head
    [checkout] = [s for s in steps_of(refresh) if "actions/checkout@v4" in s]
    assert "with:\n          ref: ${{ needs.tests.outputs.ref || github.sha }}" in checkout
    # The decision reaches the refresh in three places only: its condition, its checkout and the record below.
    assert refresh.count("needs.tests.outputs.") == 6 and "steps.decide" not in refresh
    names = [line.strip()[len("- name: "):] for line in refresh.splitlines() if line.strip().startswith("- name: ")]
    at = names.index("Record which commit tonight runs")
    assert names[at - 1] == "Install the site's tools" and names[at + 1] == "Restore the download cache"
    record = step(text, "Record which commit tonight runs")
    for env in ("VERDICT: ${{ needs.tests.outputs.verdict }}", "FAILED: ${{ needs.tests.outputs.failed }}",
                "MAIN_COMMIT: ${{ needs.tests.outputs.main }}", "RAN_COMMIT: ${{ needs.tests.outputs.ref }}"):
        assert env in record, env
    assert "continue-on-error: true" in record
    script = record.split("run: |", 1)[1]
    assert "${{" not in script
    assert "--tests data/out/tests/outcome.json" in step(text, "Write the run status")
    # What the step writes is what the status reads.
    one_liner = re.search(r"python -c '([^']*)' > data/out/tests/outcome.json", script).group(1)
    env = {**os.environ, "VERDICT": "fallback", "FAILED": "worker,mail", "MAIN_COMMIT": MAIN, "RAN_COMMIT": LIVE}
    written = subprocess.run([sys.executable, "-c", one_liner], env=env, capture_output=True, text=True, check=True)
    assert nightly.tests_outcome(json.loads(written.stdout)) == {
        "verdict": "fallback", "failed": ["worker", "mail"], "main": MAIN, "ran": LIVE}


def test_the_record_goes_on_top_of_main_whichever_commit_the_night_ran():
    record = code(step(WORKFLOW.read_text(encoding="utf-8"), "Record the run so the schedule stays enabled"))
    order = [
        "for attempt in 1 2 3; do",
        "if git fetch --quiet origin main; then",
        "git reset --quiet --soft FETCH_HEAD",
        "git read-tree FETCH_HEAD",
        "git add LAST_RUN.md",
        "if git diff --cached --quiet; then exit 0; fi",
        'TZ=UTC git commit -m "refresh: $(date -u +%Y-%m-%d)"',
        "if git push origin HEAD:main; then exit 0; fi",
    ]
    places = [record.index(line) for line in order]
    assert places == sorted(places)
    # Never a rebase or a checkout: the files on the runner stay the night's own.
    for gone in ("git pull", "rebase", "git checkout", "--hard"):
        assert gone not in record, gone


def test_the_accounts_database_is_exported_on_sundays_into_slots_of_its_own():
    text = WORKFLOW.read_text(encoding="utf-8")
    names = [line.strip()[len("- name: "):] for line in text.splitlines() if line.strip().startswith("- name: ")]
    title = "Weekly export of the accounts database (Sundays UTC, kept eight weeks)"
    at = names.index(title)
    assert names[at - 1] == "Weekly snapshot (Sundays UTC, kept eight weeks)" and at < names.index("Write the run status")
    export = step(text, title)
    assert "id: accounts_snapshot" in export and "if: ${{ !cancelled() }}" in export
    assert "continue-on-error: true" in export and "steps." not in code(export)
    slot = "slot=$(( $(date -u +%s) / 604800 % 8 ))"
    assert slot in export and slot in step(text, "Weekly snapshot (Sundays UTC, kept eight weeks)")
    order = [
        'echo "failed" > "$out/last_outcome.txt"',
        'if [ "$(date -u +%u)" != "7" ]; then',
        'echo "not due" > "$out/last_outcome.txt"',
        """trap 'rm -f "$out/accounts.sql" "$out/accounts.sql.gz"' EXIT""",
        slot,
        '"$WRANGLER" d1 export awardwatch-accounts --remote --output "$out/accounts.sql"',
        # The plain export goes as soon as it is gzipped; the trap removes whatever is left.
        'gzip -c "$out/accounts.sql" > "$out/accounts.sql.gz"\n          rm -f "$out/accounts.sql"\n',
        'put "$BUCKET/backups/weekly/accounts-slot-$slot.sql.gz" "$out/accounts.sql.gz"',
        'put "$BUCKET/backups/weekly/accounts-latest.sql.gz" "$out/accounts.sql.gz"',
        'echo "saved" > "$out/last_outcome.txt"',
    ]
    places = [export.index(line) for line in order]
    assert places == sorted(places)
    # The file holds addresses: nothing prints it, and the only uploads are the two copies.
    assert "cat " not in code(export) and code(export).count("r2 object put") == 1
    # The restore never takes it for a database snapshot.
    for key in ("backups/weekly/accounts-latest.sql.gz", "backups/weekly/accounts-slot-3.sql.gz"):
        assert not resilience.WEEKLY_RE.match(key), key
    assert "--accounts-backup-outcome data/out/accounts_backup/last_outcome.txt" in step(text, "Write the run status")


# -- the gate: every schedule and the Worker's dispatch alike, by the runner's clock ------------


GATED_LINE = "GATED: ${{ github.event_name == 'schedule' || inputs.gate == 'true' }}"
GATE_COMMAND = ('python -m awardwatch_pipeline.nightly gate --status data/gate/status.json '
                '--now "$(date -u +%Y-%m-%dT%H:%M:%SZ)"')


def test_the_triggers_are_github_s_three_schedules_and_a_dispatch_with_one_input():
    text = WORKFLOW.read_text(encoding="utf-8")
    on = text.split("\non:\n", 1)[1].split("\n\n", 1)[0]
    assert re.findall(r"^  (\w+):", on, re.M) == ["schedule", "workflow_dispatch"]
    # The fallback for the Worker's dispatch at the same times (site/test/dispatch.test.ts holds the two equal).
    assert re.findall(r'^    - cron: "([^"]+)"$', on, re.M) == ["30 12 * * *", "30 16 * * *", "30 20 * * *"]
    dispatch = code(on.split("  workflow_dispatch:\n", 1)[1]).splitlines()
    assert dispatch[:2] == ["    inputs:", "      gate:"]
    fields = dict(line.strip().split(": ", 1) for line in dispatch[2:])
    assert set(fields) == {"description", "type", "default"}
    assert fields["type"] == "string" and fields["default"] == '"false"'
    assert fields["description"].startswith('"true asks the gate first') and "false runs the night" in fields["description"]


def test_the_gate_asks_every_gated_trigger_alike_with_the_runner_s_clock():
    text = WORKFLOW.read_text(encoding="utf-8")
    plain = code(text)
    gate = jobs_of(text)["gate"]
    head = gate.split("\n    steps:\n", 1)[0]
    assert f"\n      {GATED_LINE}\n" in head
    # The input reaches the workflow in that one environment line, as a comparison, and nothing tells the
    # schedules apart by their cron strings any more.
    assert [line.strip() for line in plain.splitlines() if "inputs." in line] == [GATED_LINE]
    for gone in ("github.event.schedule", "'30 12 * * *'", "RETRY"):
        assert gone not in plain, gone
    assert "--today" not in code(gate)
    steps = steps_of(gate)
    # A run started by hand only says so; every other step runs for a gated trigger alone and may fail.
    assert steps[0].lstrip(" -").startswith("name: A run started by hand") and "if: ${{ env.GATED != 'true' }}" in steps[0]
    for block in steps[1:]:
        assert "if: ${{ env.GATED == 'true' }}" in block and "continue-on-error: true" in block, block.splitlines()[0]
    decide = steps[-1]
    assert step_id(decide) == "decide"
    order = ['"$WRANGLER" r2 object get --remote "$BUCKET/status.json" --file data/gate/status.json',
             "rm -f data/gate/status.json", GATE_COMMAND]
    places = [decide.index(line) for line in order]
    assert places == sorted(places)
    # The time is the runner's clock; no event or dispatcher text reaches the script.
    script = decide.split("run: |", 1)[1]
    assert "${{" not in script and "inputs" not in script and "github." not in script
    # What date -u writes there is what the helper reads, in UTC.
    written = datetime(2026, 11, 19, 1, 56, 4, tzinfo=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert resilience._parse_iso(written) == datetime(2026, 11, 19, 1, 56, 4, tzinfo=timezone.utc)
    # The gate's one output, and the jobs after it keep their conditions on it.
    assert "    outputs:\n      skip: ${{ steps.decide.outputs.skip }}\n" in head
    jobs = jobs_of(text)
    assert "    if: ${{ !cancelled() && needs.gate.outputs.skip != 'true' }}" in jobs["tests"]
    assert ("    if: ${{ !cancelled() && needs.gate.outputs.skip != 'true' "
            "&& needs.tests.outputs.verdict != 'blocked' }}") in jobs["refresh"]


def test_the_gate_command_as_the_workflow_runs_it(tmp_path, monkeypatch):
    gh = tmp_path / "gh_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(gh))
    status = tmp_path / "status.json"
    status.write_text(json.dumps({"run_at": "2026-11-19T14:48:10+00:00", "run_started": "2026-11-19T12:44:10+00:00",
                                  "ok": True, "stages": [], "steps": {"deploy": "success"}}), encoding="utf-8")
    for now, skip in (("2026-11-19T13:31:00Z", "true"),   # GitHub's late 12:30 schedule after the Worker's run
                      ("2026-11-19T20:53:00Z", "true"),   # GitHub's very late one
                      ("2026-11-20T01:56:00Z", "true"),   # a stray trigger after midnight
                      ("2026-11-20T12:30:05Z", "false")):  # the next day's slot
        gh.unlink(missing_ok=True)
        assert nightly.main(["gate", "--status", str(status), "--now", now]) == 0
        assert gh.read_text() == f"skip={skip}\n", now


def test_every_r2_and_d1_call_in_both_deploying_workflows_carries_remote():
    for path in (WORKFLOW, WORKFLOW.parent / "deploy-site.yml"):
        for line in code(path.read_text(encoding="utf-8")).splitlines():
            for call in re.findall(r'"\$WRANGLER" ((?:r2|d1) .*)', line):
                assert "--remote" in call, f"{path.name}: {line.strip()}"


# -- a night whose database failed its check deploys nothing ------------------------------------

BUNDLE_IF = ("if: ${{ !cancelled() && steps.verify.outputs.export_ok == 'true' "
             "&& steps.verify.outputs.db_ok == 'true' }}")
AFTER_BUNDLE = "if: ${{ !cancelled() && steps.bundle.outcome == 'success' }}"
DB_FELL = "tenders fell from 2 to 1 rows"
# The steps' outcomes on such a night as the workflow passes them to the status.
HELD = {"restore": "success", "pipeline": "success", "verify": "success", "deploy": "skipped", "save_db": "skipped",
        "save_files": "skipped"}


def test_the_bundle_and_so_the_deploy_wait_on_both_checks():
    refresh = jobs_of(WORKFLOW.read_text(encoding="utf-8"))["refresh"]
    blocks = {step_id(s): s for s in steps_of(refresh) if step_id(s)}
    # The bundle as it was, its condition aside: the same name, the same three commands, no other line.
    assert [line.strip() for line in code(blocks["bundle"]).splitlines() if line.strip()] == [
        "name: Bundle the static data for the site", "id: bundle", BUNDLE_IF, "run: |",
        "rm -rf site/public/data", "cp -r data/out/static site/public/data",
        "tar -czf data/out/static.tar.gz -C data/out static"]
    # The steps after it keep their own conditions, so on such a night they skip with it: the version record and
    # the deploy wait on the bundle; the smoke test, the buyer lookup, IndexNow and the save of the public files
    # on the deploy; the rollback on the smoke test.
    for name in ("version", "deploy"):
        assert f"\n        {AFTER_BUNDLE}\n" in blocks[name], name
    for name in ("smoke", "intraday_lookup", "indexnow", "save_files"):
        assert "steps.deploy.outcome == 'success'" in blocks[name], name
    assert "steps.smoke.outputs.verdict == 'broken'" in blocks["rollback"]
    # The two syncs, the link sample and the save already waited on db_ok; the bundle is the one new reader.
    assert code(refresh).count("steps.verify.outputs.db_ok == 'true'") == 5
    for name in ("search", "records", "bundle", "link_sample", "save_db"):
        assert "steps.verify.outputs.db_ok == 'true'" in blocks[name], name
    # Nothing else about the deploy changed: its folder, its three tries.
    deploy = code(blocks["deploy"])
    assert "working-directory: site" in deploy and 'if npx wrangler deploy "$@"; then exit 0; fi' in deploy


def test_a_night_whose_database_failed_its_check_says_nothing_was_deployed_and_runs_again(tmp_path, monkeypatch):
    # The verify command's own record of such a night: the database lost rows, the export passed.
    db = tmp_path / "awardwatch.sqlite"
    make_db(db, tenders=1)
    write_export(tmp_path / "static")
    restore = tmp_path / "restore.json"
    restore.write_text(json.dumps({"source": "backup", "counts": {"organizations": 3, "tenders": 2}}))
    gh = tmp_path / "gh_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(gh))
    verified = tmp_path / "verify.json"
    assert nightly.main(["verify", "--db", str(db), "--static", str(tmp_path / "static"), "--restore", str(restore),
                         "--out", str(verified)]) == 0
    assert gh.read_text() == "db_ok=false\nexport_ok=true\n"
    started = tmp_path / "run_started.txt"
    started.write_text("2026-10-22T12:44:10Z")
    out = tmp_path / "status.json"
    steps = [arg for name, outcome in HELD.items() for arg in ("--step", f"{name}={outcome}")]
    assert nightly.main(["status", "--db", str(db), "--started-file", str(started), "--verify", str(verified),
                         *steps, "--out", str(out)]) == 0
    status = json.loads(out.read_text(encoding="utf-8"))
    said = f"nothing was deployed because the database check failed: {DB_FELL}"
    assert nightly.DB_HELD_BACK + DB_FELL == said
    assert status["stages"] == [{"source": "checks", "ok": False, "detail": said}]
    assert status["ok"] is False and status["steps"]["deploy"] == "skipped"
    assert resilience.attention_items(status) == [f"checks: {said}"]
    # Not ok and not deployed: the 16:30 and 20:30 starts run the night again.
    for hhmm in ("16:30", "20:30"):
        assert resilience.gate(status, datetime.fromisoformat(f"2026-10-22T{hhmm}:00+00:00"))[0] is False


def test_the_check_s_own_reasons_follow_and_other_nights_keep_their_words(tmp_path):
    db = tmp_path / "awardwatch.sqlite"
    make_db(db)

    def checks(verified, steps):
        status = nightly.run_status(db, "2000-01-01T00:00:00Z", verified, steps)
        return [s["detail"] for s in status["stages"] if s["source"] == "checks"]

    broken = "the database failed its integrity check: row 7 missing from index"
    assert checks({"db_ok": False, "export_ok": True, "problems": [broken]}, HELD) == [nightly.DB_HELD_BACK + broken]
    # Both checks failed: the database's reasons first, as verify lists them.
    assert checks({"db_ok": False, "export_ok": False, "problems": [DB_FELL, "stats.json is missing"]}, HELD) == [
        f"{nightly.DB_HELD_BACK}{DB_FELL}; stats.json is missing"]
    # The export alone failed: the words it had.
    assert checks({"db_ok": True, "export_ok": False, "problems": ["stats.json is missing"]}, HELD) == [
        "stats.json is missing"]
    # A status that says the deploy went through is never told otherwise.
    assert checks({"db_ok": False, "export_ok": True, "problems": [DB_FELL]}, {**HELD, "deploy": "success"}) == [DB_FELL]
    # The stage keeps its 200 characters, the words first.
    long = checks({"db_ok": False, "export_ok": True, "problems": ["x" * 300]}, HELD)[0]
    assert len(long) == 200 and long.startswith(nightly.DB_HELD_BACK)


# -- the search and records databases a night ahead of the pages ---------------------------------

BOTH_FAILED = ("the search and records databases were synced tonight, but tonight's deploy did not go through, so "
               "they are a night ahead of the pages until the next deploy")
RECORDS_FAILED = ("the records database was synced tonight, but tonight's deploy did not go through, so it is a "
                  "night ahead of the pages until the next deploy")
SEARCH_ROLLED = ("the search database was synced tonight, but tonight's deploy was rolled back, so it is a night "
                 "ahead of the pages until the next deploy")
BOTH_ROLLED = ("the search and records databases were synced tonight, but tonight's deploy was rolled back, so they "
               "are a night ahead of the pages until the next deploy")
VERSION = "0a1b2c3d-1111-4222-8333-444455556666"


def test_databases_synced_before_a_deploy_that_did_not_go_live_are_a_night_ahead(tmp_path):
    db = tmp_path / "awardwatch.sqlite"
    make_db(db)

    def status(steps, **kw):
        return nightly.run_status(db, "2000-01-01T00:00:00Z", {"problems": []}, steps, **kw)

    def ahead(record):
        return [n["detail"] for n in record["notices"] if n["source"] == "deploy"]

    ran = {"restore": "success", "pipeline": "success", "verify": "success"}
    failed = {**ran, "deploy": "failure", "save_files": "skipped"}
    deploy_item = f"workflow deploy: {nightly.STEP_DETAIL['deploy']}"
    # Both synced and the deploy failed: one notice, and one line on the item the failed deploy raises.
    both = status(failed, search="synced", records="synced")
    assert both["notices"] == [{"source": "deploy", "detail": BOTH_FAILED}]
    assert resilience.attention_items(both) == [f"{deploy_item}; {BOTH_FAILED}"]
    # One synced: named alone.
    one = status(failed, search="nothing to send", records="synced")
    assert ahead(one) == [RECORDS_FAILED] and resilience.attention_items(one) == [f"{deploy_item}; {RECORDS_FAILED}"]
    # Rolled back after the smoke test found the site broken: the rollback's item carries the line.
    broken = {"verdict": "broken", "detail": "/ answered 500 and 500"}
    for search, records, words in (("synced", "nothing to send", SEARCH_ROLLED), ("synced", "synced", BOTH_ROLLED)):
        rolled = status({**ran, "deploy": "success"}, search=search, records=records, smoke=broken,
                        rollback="rolled back", version_before=VERSION)
        assert ahead(rolled) == [words]
        [item] = resilience.attention_items(rolled)
        assert item.startswith("Deploy rolled back:") and item.endswith(f"and a later run tries again; {words}")
    # The deploy went through and stayed: nothing to say.
    fine = status({**ran, "deploy": "success"}, search="synced", records="synced",
                  smoke={"verdict": "ok", "detail": "5 pages answered 200"})
    assert fine["notices"] == [] and resilience.attention_items(fine) == []
    # Broken and not rolled back: the pages are tonight's, so the databases are not ahead of them.
    stuck = status({**ran, "deploy": "success"}, search="synced", records="synced", smoke=broken,
                   rollback="no version recorded")
    assert ahead(stuck) == [] and not any("night ahead" in i for i in resilience.attention_items(stuck))
    # No sync applied: nothing to say, and the failed deploy's item as it was.
    for search, records in (("nothing to send", "nothing to send"), ("failed", "failed"), (None, None),
                            ("not run", "no database")):
        quiet = status(failed, search=search, records=records)
        assert ahead(quiet) == [], (search, records)
        assert deploy_item in resilience.attention_items(quiet), (search, records)
    # The bundle failed after the syncs, so the deploy never ran and raises no item: the notice says it.
    skipped = status({**ran, "deploy": "skipped"}, search="synced", records="synced")
    assert ahead(skipped) == [BOTH_FAILED] and resilience.attention_items(skipped) == []
    # A status without the deploy's outcome says nothing; the run's ok is never changed by the notice.
    assert status(ran, search="synced", records="synced")["notices"] == []
    assert both["ok"] is False and skipped["ok"] is True
    # Fixed words, no figure.
    for words in (BOTH_FAILED, RECORDS_FAILED, SEARCH_ROLLED, BOTH_ROLLED):
        assert not re.search(r"[0-9]", words), words


def test_the_workflow_passes_what_the_notice_needs_and_moves_no_step(tmp_path, capsys):
    text = WORKFLOW.read_text(encoding="utf-8")
    names = [line.strip()[len("- name: "):] for line in text.splitlines() if line.strip().startswith("- name: ")]
    order = ["Check the database and the export", "Sync the search database", "Sync the records database",
             "Bundle the static data for the site", "Record the live Worker version",
             "Deploy the Worker with the new data as assets", "Check the live site",
             "Roll the Worker back when the deploy broke the site"]
    assert [names.index(n) for n in order] == list(range(names.index(order[0]), names.index(order[0]) + len(order)))
    status = step(text, "Write the run status")
    for flag in ("--search-outcome data/out/search/last_outcome.txt", "--records-outcome data/out/records/last_outcome.txt",
                 '--step "deploy=${{ steps.deploy.outcome }}"', "--smoke data/out/deploy/smoke.json",
                 "--rollback-outcome data/out/deploy/rollback.txt"):
        assert flag in status, flag
    # The command reads them from the files the steps write.
    db = tmp_path / "awardwatch.sqlite"
    make_db(db)
    for name in ("search", "records"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "last_outcome.txt").write_text("synced\n", encoding="utf-8")
    out = tmp_path / "status.json"
    assert nightly.main(["status", "--db", str(db), "--search-outcome", str(tmp_path / "search" / "last_outcome.txt"),
                         "--records-outcome", str(tmp_path / "records" / "last_outcome.txt"),
                         "--step", "deploy=failure", "--out", str(out)]) == 0
    assert json.loads(out.read_text(encoding="utf-8"))["notices"] == [{"source": "deploy", "detail": BOTH_FAILED}]
    # Words only, so LAST_RUN.md's notices carry it too.
    capsys.readouterr()
    assert nightly.main(["notices", "--status", str(out)]) == 0
    assert f"- deploy: {BOTH_FAILED}\n" in capsys.readouterr().out
