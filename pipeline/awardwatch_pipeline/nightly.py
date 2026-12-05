"""Checks and the run status for the nightly workflow.

The workflow calls these between its steps so that a failure anywhere never
publishes broken or empty data, never replaces a good backup with a worse
one, and always leaves a status file the site's daily check can read.

  restore   pick the database to start from: the backup, else the previous
            backup when the newest is damaged, else the newest weekly
            snapshot when both nightly sets are missing or damaged, else
            (only when nothing exists anywhere) an empty one. Exits 1 when a
            backup exists but cannot be used, so the run stops before it
            rebuilds from nothing.
  verify    check tonight's database and export; writes db_ok and export_ok
            for the save and deploy steps (to $GITHUB_OUTPUT when set).
  status    write status.json from the run's log rows, the workflow steps'
            outcomes and the checks, whatever state the run ended in, and
            print it. It holds no audience figure and no count of sign-ups
            (the audience steps and the sign-up count give a word each),
            since the run log is public.
  pack      write the backup the save step uploads: a copy of the database
            without its secondary indexes, checked, gzipped and split into
            parts of at most PART_MIB with a manifest of their SHA-256.
            Exits 1 when the copy fails its check.
  prev-set  re-split the backup the run restored from into the previous
            backup's parts, which the save step uploads before the new ones.
  split     split any gzip into a named set of parts (the weekly snapshot,
            the static bundle).
  join      join a named set of parts back into one file, checking each
            part's SHA-256 against the manifest (the site-only deploy's
            bundle). Exits 1 when the manifest is missing or does not read,
            or a part is missing or differs; nothing is left at --out then.
  gate      for a gated trigger (a schedule of GitHub's, or the Worker's
            dispatch): skip=true before 12:00 UTC, or when today's run
            already finished clean (resilience.gate), by the time the
            workflow passes.
  live-version
            the Worker version serving traffic, from Wrangler's JSON, kept
            for a rollback.
  live-commit
            for the tests job: the commit a Worker version was deployed
            from (resilience.live_commit), printed alone on stdout; exits 1
            with nothing printed when the version does not name one.
  smoke     fetch the live site after a deploy: verdict ok, broken or
            unverifiable (resilience.smoke).
  checks    the monthly expiry checks of the tokens and the domain.
  org-review
            the semi-monthly organization review: on a data date whose day
            is the 1st or the 16th, print the R2 object the workflow puts
            the merges review file under; write the record and the outcome
            the status reads (its counts become a notice, a line of the
            daily check's email).
  attention list the items needing attention and write the GitHub issue's
            texts; exits 1 when there are any. The run's notices are
            printed beside them and never counted.
  notices   print the run's notices as a section for LAST_RUN.md (nothing
            when there are none); always exits 0.
  indexnow  after a deploy that worked: send the pages changed since the
            run's start to IndexNow (indexnow.py) and write the outcome.
            Exits 1 only when the key or the payload was rejected.
  site-bundle-check
            for the site-only deploy (deploy-site.yml): compare the data
            files of an unpacked static.tar.gz with the ones the live site
            serves (resilience.bundle_check). Exits 1 on any difference, a
            missing file or an answer other than 200, so that workflow
            stops before its deploy or rolls it back after.
  rollup-views, import-search-console, views-report
            the audience roll-up (views_rollup.py), the Search Console import
            (search_console.py, then search_detail.py by page and query and
            index_sample.py, each with its own outcome file) and the monthly
            report (views_report.py); each exits 1 only when it failed (the
            import: only when the daily totals failed).
  funnel-sql, funnel, figures-line
            the account funnel (funnel.py): the count statement, the row
            and line kept in R2's private views/ prefix, and on the night
            the monthly report is written that line with the month's
            figures joined on (funnel.with_month). None prints a figure.
  prune-downloads
            after an upload of the public files that saved every one: list
            downloads/ in R2 and find the yearly files tonight's export no
            longer writes (stale). PRUNE_MODE "delete" (as shipped since
            2026-11-21) removes each, behind the three checks that keep
            the database and its backups from a removal; "report" names
            them in a notice and deletes nothing.
            Writes the outcome word and the record the status reads.

Backups travel in parts. Wrangler refuses a single R2 upload above 300 MiB,
and the database holds every published contract and grant agreement, so its
gzip passes that. A set is the parts <name>.000, <name>.001, ... and the
manifest <name>.parts, which lists each part's SHA-256 in order in the
SHA256SUMS layout. The manifest is uploaded last, so a set whose upload
stopped part way fails its hashes and the restore moves on to the previous
set; parts left over from a larger set are never read, since the manifest
names the parts that belong. A backup saved as one file (<name> alone) still
restores.

The static bundle (static.tar.gz, the data files the deploy published)
passes the same limit and travels the same way: the save step splits it into
static.tar.gz.000, ... and static.tar.gz.parts, uploads the parts and, once
every one is in, the manifest, and the site-only deploy downloads the set and
joins it. It has never been saved as one file, so there is no single-file
form to read.

The R2 transfers stay in the workflow, apart from the weekly snapshot's
listing and download and the prune's listing and removals, which Wrangler
has no command for; these commands read the files the workflow leaves.
verify, status, gate, live-version, smoke and
checks report what they find in their output and never stop the run. The
gate and attention commands run before the pipeline is installed, so this
module imports only the standard library at load; the audience and Search
Console modules are imported by their own commands.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import config, indexnow, resilience

log = logging.getLogger("awardwatch_pipeline.nightly")

BACKUP = "awardwatch.sqlite.gz"
PREVIOUS = "awardwatch.sqlite.prev.gz"
MISSING_TEXT = "specified key does not exist"
PARTS_SUFFIX = ".parts"
# Wrangler refuses a single-object R2 upload above 300 MiB
# (MAX_UPLOAD_SIZE_BYTES in its source); a part stays well under it.
PART_MIB = 250
# Three digits in a part's name: a thousand parts of 250 MiB is far beyond
# any database this pipeline will hold.
MAX_PARTS = 1000
SHA_RE = re.compile(r"^[0-9a-f]{64}$")
# The nightly sets' part names, the only ones the restore accepts from a
# manifest (the workflow filters with the same pattern before it downloads).
NIGHTLY_PART_RE = re.compile(r"^awardwatch\.sqlite(\.prev)?\.gz\.\d{3}$")

# How far a count may fall between the restored backup and tonight's database
# before the new one is held back. The CanadaBuys tables (tender and award
# notices, contract history) are upserted and never deleted from, so any fall
# is a fault. Published contracts and grants are rewritten whole each run from
# files the publisher regenerates every day; a department withdrawing a
# quarter or two moves the count by a few per cent, while a file cut short in
# transit or a changed layout that drops rows moves it by half or more.
# Organizations no record points to are removed each night, and a change to
# the name rules merges spellings, so they get the same margin.
MIN_SHARE = {
    "tenders": 1.0,
    "awards": 1.0,
    "contract_history": 1.0,
    "contracts": 0.5,
    "grants": 0.5,
    "organizations": 0.5,
}
# The Worker accepts 20,000 files per version (its own assets included) and
# 25 MiB per file.
MAX_FILES = 19_000
MAX_FILE_BYTES = 25 * 1024 * 1024
# A file this much older than the run's start is left over from an earlier run.
CLOCK_SLACK_S = 120
# A part the export's sitemap index names, by its file name (export_static.write_sitemaps).
SITEMAP_PART_RE = re.compile(r"<sitemap><loc>[^<]*/(sitemap-[A-Za-z0-9-]+\.xml)</loc>")

# The longest notice part status.json keeps.
NOTICE_PART_MAX = 1200

# The notice for a night the alert sign-ups were not counted.
INTEREST_NOTICE = "the alert sign-ups were not counted tonight (the D1 query failed or did not run); the next run counts again"

# The notice for a night the account funnel's record (funnel.py) was not saved
# to R2. It names no figure: the notices go to the public LAST_RUN.md.
FUNNEL_NOTICE = ("the account funnel's record and line were not saved to R2 tonight (views/funnel.csv); "
                 "the next run counts its own day")

# The notices for Search Console's figures by page and query (search_detail.py)
# and the index sample (index_sample.py), when either did not finish. Words
# only: the notices go to the public LAST_RUN.md.
SEARCH_DETAIL_NOTICE = ("Search Console's figures by page and by query were not imported tonight "
                        "(views/search_pages.csv, views/search_queries.csv); the next run catches up")
INDEX_SAMPLE_NOTICES = {
    "not permitted": ("the index sample was refused by Search Console (HTTP 403): the service account may inspect "
                      "no page of the property; docs/search-engines.md, section 6, says what to grant"),
    "rate limited": "the index sample was stopped by Search Console's limit (HTTP 429); the next run samples again",
    "failed": "the index sample did not finish tonight (views/index_sample.csv); the next run samples again",
}

# The notice for a night the records database was not synced because it does
# not exist yet: wrangler.jsonc still holds the placeholder id (docs/analytics.md).
RECORDS_NOTICE = "the records database is not created yet, so the analytics views answer unavailable; docs/analytics.md has the steps"

# The nightly link sample (link_sample.py, docs/link-sampling.md): the line
# naming the records whose government page was found gone (404 or 410) since
# the daily check last read a status (gone_since_check), without their
# addresses, so no email carries a dead link and one email names each record
# (links_gone); and the notice for a sample that did not finish. GONE_NAMED
# bounds the records the line names; BROKEN_KEPT the lists status.json
# carries; a night's sample is 40 links.
LINK_GONE_NOTICE = "no longer found at the source (404 or 410), named this once: {named}"
GONE_NAMED = 10
# A smoke test that could not confirm every page (unverifiable): never a rollback, but said, since a page answering
# from the edge goes unchecked. The detail is in smoke_detail.
SMOKE_NOTICE = ("the check of the live site after the deploy could not confirm every page (smoke_detail names them); "
                "an answer from the edge means the runner was challenged, so check the AWARDWATCH_CHECK_KEY secret")
LINK_FAILED_NOTICE = "the sample of outbound government links did not finish; the next run draws another"
BROKEN_KEPT = 100

# The notices for a night one of the same-day refresh's steps failed (docs/intraday.md).
INTRADAY_NOTICES = {
    "intraday_lookup": "the buyer lookup for the same-day refresh was not saved; the intraday job keeps the one R2 has",
    "intraday_prune": "the same-day notices older than two days were not pruned; the next run prunes them",
}

# The semi-monthly organization review (the operator's ruling of 2026-11-07): on a
# data date whose day of the month is one of ORG_REVIEW_DAYS, the workflow puts
# the merges review file (merges.REVIEW_FILE; its headline counts are
# merges.SUMMARY_FILE beside it) in R2 under ORG_REVIEW_OBJECT, and the run
# status carries the counts as a notice, a line of the daily check's email.
# Other nights the file stays on the runner. The names are written here, not
# imported, because this module loads only the standard library;
# test_nightly holds them equal to merges'.
ORG_REVIEW_DAYS = (1, 16)
ORG_REVIEW_FILE = "organization-merges.txt"
ORG_REVIEW_SUMMARY = "organization-merges.json"
ORG_REVIEW_OBJECT = "review/organization-merges-{date}.txt"

# What the tests job decided (nightly.yml, job "tests"), as the refresh's
# first steps write it to data/out/tests/outcome.json: "passed" (main passed
# its four checks and the night runs it) or "fallback" (a check failed and
# the night runs the commit that was live). A blocked night runs no refresh,
# so it writes no status.
TESTS_VERDICTS = ("passed", "fallback")

# The checks' stage on a night whose database failed its check (db_ok false)
# and that deployed nothing: the workflow's bundle, and so the deploy, wait on
# db_ok as well as export_ok. The check's own reasons follow.
DB_HELD_BACK = "nothing was deployed because the database check failed: "

STEP_DETAIL = {
    "restore": "the database could not be restored, so nothing else ran",
    "pipeline": "the pipeline exited with an error (see the stage rows)",
    "verify": "the checks could not run",
    "deploy": "the deploy failed; the site keeps the previous data",
    "save_db": "the database backup was not saved; R2 keeps the previous one",
    "save_files": "the public files were not all saved to R2",
}


# -- database ---------------------------------------------------------------


def _readable(path: Path) -> sqlite3.Connection | None:
    if not path.exists() or path.stat().st_size == 0:
        return None
    return sqlite3.connect(str(path))


def table_counts(conn: sqlite3.Connection) -> dict[str, int]:
    out: dict[str, int] = {}
    for table in MIN_SHARE:
        try:
            out[table] = int(conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
        except sqlite3.Error:
            out[table] = 0
    return out


def check_db(path: Path, before: dict[str, int] | None = None) -> tuple[list[str], dict[str, int]]:
    """Problems with the database at path, and its table counts.

    Folds the write-ahead log into the main file first, so the file itself
    holds every committed row (the pack reads through the log as well).
    """
    conn = _readable(path)
    if conn is None:
        return ["the database file is missing or empty"], {}
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        result = [r[0] for r in conn.execute("PRAGMA quick_check")]
        if result != ["ok"]:
            return [f"the database failed its integrity check: {'; '.join(result)[:200]}"], {}
        counts = table_counts(conn)
    except sqlite3.Error as exc:
        return [f"the database cannot be read: {exc}"], {}
    finally:
        conn.close()
    problems = []
    for table, share in MIN_SHARE.items():
        was = (before or {}).get(table, 0)
        if was and counts.get(table, 0) < was * share:
            problems.append(f"{table} fell from {was} to {counts.get(table, 0)} rows")
    return problems, counts


# -- sets of parts ----------------------------------------------------------


def part_name(base_name: str, n: int) -> str:
    return f"{base_name}.{n:03d}"


def glob_escape(text: str) -> str:
    """A name as a literal inside a glob pattern."""
    return re.sub(r"([\[\]*?])", r"[\1]", text)


def split_parts(src_gz: Path, dest_dir: Path, base_name: str, part_bytes: int) -> list[str]:
    """Write src_gz as base_name.000, .001, ... of at most part_bytes each, and
    base_name.parts listing each part's SHA-256 in order. Returns the part names.

    Parts of the same name already in dest_dir go first, so a smaller set is
    never uploaded beside the leftovers of a larger one. The manifest is
    written last, through a partial file, in the order the upload follows."""
    if part_bytes <= 0:
        raise ValueError("a part must hold at least one byte")
    dest_dir.mkdir(parents=True, exist_ok=True)
    for old in dest_dir.glob(f"{glob_escape(base_name)}.[0-9][0-9][0-9]"):
        old.unlink()
    manifest = dest_dir / (base_name + PARTS_SUFFIX)
    manifest.unlink(missing_ok=True)
    names: list[str] = []
    lines: list[str] = []
    with src_gz.open("rb") as fin:
        while True:
            if len(names) >= MAX_PARTS:
                raise ValueError(f"{src_gz.name} needs more than {MAX_PARTS} parts")
            name = part_name(base_name, len(names))
            digest = hashlib.sha256()
            written = 0
            with (dest_dir / name).open("wb") as fout:
                while written < part_bytes:
                    chunk = fin.read(min(1 << 20, part_bytes - written))
                    if not chunk:
                        break
                    fout.write(chunk)
                    digest.update(chunk)
                    written += len(chunk)
            if written == 0 and names:
                # The file ended exactly on a part boundary.
                (dest_dir / name).unlink()
                break
            names.append(name)
            lines.append(f"{digest.hexdigest()}  {name}\n")
            if written < part_bytes:
                break
    partial = manifest.with_name(manifest.name + ".partial")
    partial.write_text("".join(lines), encoding="utf-8", newline="\n")
    partial.replace(manifest)
    return names


def read_manifest(path: Path, base_name: str) -> list[tuple[str, str]]:
    """[(sha256, part name)] in order. Raises ValueError when a line does not
    read, a name is not base_name.NNN counting up from 000, or there is none."""
    entries: list[tuple[str, str]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        fields = line.split()
        if len(fields) != 2 or not SHA_RE.match(fields[0]):
            raise ValueError(f"{path.name} has a line that does not read: {line[:80]!r}")
        want = part_name(base_name, len(entries))
        if fields[1] != want:
            raise ValueError(f"{path.name} names {fields[1][:80]!r} where {want} belongs")
        entries.append((fields[0], fields[1]))
    if not entries:
        raise ValueError(f"{path.name} lists no part")
    return entries


def join_parts(folder: Path, entries: list[tuple[str, str]], dest: Path) -> str | None:
    """Concatenate the listed parts in folder into dest, checking each hash;
    the reason when a part is missing or differs (nothing is left at dest then)."""
    partial = dest.with_name(dest.name + ".joining")
    try:
        with partial.open("wb") as fout:
            for sha, name in entries:
                part = folder / name
                if not part.exists():
                    return f"{name} is missing"
                digest = hashlib.sha256()
                with part.open("rb") as fin:
                    for chunk in iter(lambda: fin.read(1 << 20), b""):
                        digest.update(chunk)
                        fout.write(chunk)
                if digest.hexdigest() != sha:
                    return f"{name} does not match its manifest (an upload stopped part way?)"
        partial.replace(dest)
        return None
    except OSError as exc:
        return f"the parts could not be joined ({exc})"[:200]
    finally:
        partial.unlink(missing_ok=True)


# -- restore ----------------------------------------------------------------


def _gunzip(src: Path, dest: Path) -> str | None:
    """Decompress src to dest; the reason when it is not a complete gzip file."""
    try:
        with gzip.open(src, "rb") as fin, dest.open("wb") as fout:
            shutil.copyfileobj(fin, fout, 1 << 20)
        return None
    except (OSError, EOFError) as exc:
        dest.unlink(missing_ok=True)
        return f"not a complete gzip file ({exc})"


def _download(folder: Path, key: str) -> tuple[str, str]:
    """('ok' | 'missing' | 'failed', detail) for one download the workflow attempted."""
    exit_file = folder / f"{key}.exit"
    log_file = folder / f"{key}.log"
    log_text = log_file.read_text(encoding="utf-8", errors="replace") if log_file.exists() else ""
    code = exit_file.read_text(encoding="utf-8").strip() if exit_file.exists() else ""
    if code == "0" and (folder / key).exists() and (folder / key).stat().st_size > 0:
        return "ok", ""
    if MISSING_TEXT in log_text.lower():
        return "missing", ""
    tail = " ".join(log_text.split())[-200:]
    return "failed", f"download failed (exit {code or 'unknown'}): {tail}" if tail else f"download failed (exit {code or 'unknown'})"


def _candidate(folder: Path, key: str) -> tuple[str, str]:
    """('ok' | 'missing' | 'failed' | 'unusable', detail) for one backup in
    either form; on 'ok' the whole gzip is at folder/key.

    The parts form comes first. A manifest R2 said does not exist sends the
    restore to the single file; a manifest that failed to download does not,
    since the set it names may be the good one. A listed part R2 says does
    not exist, or one whose hash differs, makes the set unusable; a part whose
    download failed leaves it unknown ('failed'), which stops the run rather
    than falling back past a backup that may be whole. A manifest the workflow
    never asked for (no .exit file beside it) counts as missing."""
    manifest = key + PARTS_SUFFIX
    if not (folder / f"{manifest}.exit").exists():
        return _download(folder, key)
    state, detail = _download(folder, manifest)
    if state == "failed":
        return "failed", f"manifest: {detail}"
    if state == "missing":
        return _download(folder, key)
    try:
        entries = read_manifest(folder / (key + PARTS_SUFFIX), key)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        return "unusable", str(exc)[:200]
    for _sha, name in entries:
        if not NIGHTLY_PART_RE.match(name):
            return "unusable", f"the manifest names {name[:80]!r}, which is not a backup part"
        part_state, part_detail = _download(folder, name)
        if part_state == "missing":
            return "unusable", f"{name} is listed but not in R2"
        if part_state == "failed":
            return "failed", f"{name}: {part_detail}"
    why = join_parts(folder, entries, folder / key)
    return ("unusable", why) if why else ("ok", "")


def _drop_sidecars(db: Path) -> None:
    for suffix in ("-wal", "-shm"):
        Path(f"{db}{suffix}").unlink(missing_ok=True)


def restore(folder: Path, db: Path, weekly: resilience.R2Rest | None = None) -> tuple[bool, str, str, dict[str, int]]:
    """Choose the starting database. Returns (go on, source, message, table
    counts), source being 'backup', 'previous', 'weekly' or 'none' (a first
    run). restore_record has the same decision with the weekly snapshot's
    key and upload time."""
    ok, record = restore_record(folder, db, weekly)
    return ok, record["source"], record["message"], record["counts"]


def restore_record(folder: Path, db: Path, weekly: resilience.R2Rest | None = None) -> tuple[bool, dict[str, Any]]:
    """(go on, the restore record written to restore.json).

    weekly reads the bucket's weekly snapshots; None (no token on a dev
    machine) leaves the decision to the two nightly backups."""
    tried: list[str] = []
    states = {}
    for key, source in ((BACKUP, "backup"), (PREVIOUS, "previous")):
        state, detail = _candidate(folder, key)
        states[key] = state
        if state != "ok":
            if state != "missing":
                tried.append(f"{key}: {detail}")
            continue
        why = _gunzip(folder / key, db)
        if why is None:
            problems, counts = check_db(db)
            if not problems:
                return True, {"source": source, "message": f"restored from {key}", "counts": counts}
            why = problems[0]
            db.unlink(missing_ok=True)
        states[key] = "unusable"
        tried.append(f"{key}: {why}")
    _drop_sidecars(db)
    both_missing = states.get(BACKUP) == "missing" and states.get(PREVIOUS) == "missing"
    # Only when R2 answered for both backups. A download that failed may hide a
    # good backup, and a week-old snapshot saved over it would lose the days
    # between, so an outage still stops the run.
    answered = all(states.get(k) in ("missing", "unusable") for k in (BACKUP, PREVIOUS))
    if weekly is not None and answered:
        return _restore_weekly(folder, db, weekly, tried, both_missing)
    if both_missing:
        db.unlink(missing_ok=True)
        return True, {"source": "none", "message": "no backup in R2: first run, starting from an empty database", "counts": {}}
    # A backup exists (or may exist) but none could be used. Starting from an
    # empty database would rebuild the site from nothing and then replace the
    # backup with it, so the run stops here instead.
    return False, {"source": "none", "message": "; ".join(tried) or "no backup could be used", "counts": {}}


WEEKLY_FILE = "weekly.sqlite.gz"


def _fetch_weekly(folder: Path, weekly: resilience.R2Rest, key: str, dest: Path) -> str | None:
    """Download the weekly snapshot at key (a set's manifest, or a single file)
    into dest as one gzip; the reason when it is not whole. Raises
    resilience.R2Error when R2 does not answer as expected."""
    if not key.endswith(PARTS_SUFFIX):
        weekly.download(key, dest)
        return None
    prefix, _, manifest_name = key.rpartition("/")
    base = manifest_name[: -len(PARTS_SUFFIX)]
    raw = weekly.get_bytes(key, max_bytes=1 << 20)
    if raw is None:
        return f"{key} is listed but not in R2"
    local = folder / "weekly"
    local.mkdir(parents=True, exist_ok=True)
    (local / manifest_name).write_bytes(raw)
    try:
        entries = read_manifest(local / manifest_name, base)
    except (UnicodeDecodeError, ValueError) as exc:
        return str(exc)[:200]
    for _sha, name in entries:
        weekly.download(f"{prefix}/{name}" if prefix else name, local / name)
    return join_parts(local, entries, dest)


def _restore_weekly(folder: Path, db: Path, weekly: resilience.R2Rest, tried: list[str],
                    both_missing: bool) -> tuple[bool, dict[str, Any]]:
    def stop() -> tuple[bool, dict[str, Any]]:
        _drop_sidecars(db)
        return False, {"source": "none", "message": "; ".join(tried) or "no backup could be used", "counts": {}}

    try:
        newest = weekly.newest_weekly()
    except resilience.R2Error as exc:
        # Unknown whether a snapshot exists, so neither a fresh start nor a
        # restore: the run stops and the next one asks again.
        tried.append(f"weekly snapshots: {exc}")
        return stop()
    if newest is None:
        if both_missing:
            db.unlink(missing_ok=True)
            return True, {"source": "none", "counts": {},
                          "message": "no backup and no weekly snapshot in R2: first run, starting from an empty database"}
        tried.append("weekly snapshots: none in R2")
        return stop()
    key, uploaded = newest
    dest = folder / WEEKLY_FILE
    try:
        why = _fetch_weekly(folder, weekly, key, dest)
    except resilience.R2Error as exc:
        tried.append(f"{key}: {exc}")
        return stop()
    if why is None:
        why = _gunzip(dest, db)
    if why is None:
        problems, counts = check_db(db)
        if not problems:
            before = "; ".join(tried) if tried else "both nightly backups are missing"
            return True, {"source": "weekly", "counts": counts, "weekly_key": key, "weekly_uploaded": uploaded,
                          "message": f"restored from the weekly snapshot {key} (uploaded {uploaded}); {before}"[:600]}
        why = problems[0]
        db.unlink(missing_ok=True)
    tried.append(f"{key}: {why}")
    return stop()


# -- export -----------------------------------------------------------------


def _parse_time(text: str | None) -> float | None:
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.strip().replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _load(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _count(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def check_export(static: Path, started: float | None, before_organizations: int = 0) -> list[str]:
    """Problems that should keep tonight's export off the site."""
    if not static.is_dir():
        return ["no export was written"]
    problems: list[str] = []
    stats_path = static / "stats.json"
    if not stats_path.exists():
        return ["stats.json is missing"]
    if started is not None and stats_path.stat().st_mtime < started - CLOCK_SLACK_S:
        problems.append("stats.json is left over from an earlier run")
    organizations = 0
    try:
        stats = _load(stats_path)
        counted = _count(stats["counts"]["organizations"])
        if not isinstance(stats.get("data_as_of"), str):
            problems.append("stats.json has no data date")
        if counted is None:
            problems.append("stats.json has no organization count")
        else:
            organizations = counted
            # No organization at all is fine only where the restored database
            # had none either (a first run, before any record names a
            # supplier); after a night that had some, it is a broken run.
            if before_organizations and organizations < before_organizations * MIN_SHARE["organizations"]:
                problems.append(f"stats.json counts {organizations} organizations, down from {before_organizations}")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        problems.append(f"stats.json cannot be read: {exc}"[:200])
    # The open notices are the tender pages' list and the site-only deploy's
    # second bundle file.
    try:
        if not isinstance(_load(static / "tenders" / "open.json"), list):
            problems.append("tenders/open.json has the wrong shape")
    except (OSError, ValueError) as exc:
        problems.append(f"tenders/open.json cannot be read: {exc}"[:200])
    if organizations > 0 and not any((static / "profiles").glob("*.json")):
        problems.append("no profile files were written")
    index = static / "sitemaps" / "index.xml"
    if not index.exists():
        problems.append("sitemaps/index.xml is missing")
    else:
        # The site serves each part the index names from this folder (site/src/sitemaps.ts), so a name with no
        # file would be a 404 the index sends every crawler to.
        try:
            named = SITEMAP_PART_RE.findall(index.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            named = []
            problems.append(f"sitemaps/index.xml cannot be read: {exc}"[:200])
        missing = [name for name in named if not (static / "sitemaps" / name).is_file()]
        if missing:
            problems.append(f"sitemaps/index.xml names {len(missing)} parts with no file, first {missing[0]}")
    files = [p for p in static.rglob("*") if p.is_file()]
    if len(files) > MAX_FILES:
        problems.append(f"{len(files)} files, more than the {MAX_FILES} a deploy can carry")
    too_big = [p for p in files if p.stat().st_size > MAX_FILE_BYTES]
    if too_big:
        problems.append(f"{len(too_big)} files over 25 MiB, first {too_big[0].relative_to(static).as_posix()}")
    return problems


def verify(db: Path, static: Path, started: float | None, before: dict[str, int]) -> dict[str, Any]:
    db_problems, counts = check_db(db, before)
    export_problems = check_export(static, started, before.get("organizations", 0))
    return {
        "db_ok": not db_problems,
        "export_ok": not export_problems,
        "problems": db_problems + export_problems,
        "counts": counts,
    }


# -- status -----------------------------------------------------------------


def run_status(
    db: Path, started: str | None, verify_result: dict[str, Any] | None, steps: dict[str, str],
    now: datetime | None = None, *, search: str | None = None, records: str | None = None, views: str | None = None,
    restore_info: dict[str, Any] | None = None, smoke: dict[str, Any] | None = None,
    rollback: str | None = None, version_before: str | None = None, checks: dict[str, Any] | None = None,
    indexnow_outcome: str | None = None, search_console: str | None = None, views_report: str | None = None,
    interest: dict[str, int] | None = None, interest_tried: bool = False,
    intraday_lookup: str | None = None, intraday_prune: str | None = None,
    intraday_lookup_bytes: int | None = None,
    link_sample: str | None = None, link_sample_broken: list[dict[str, Any]] | None = None,
    link_sample_hosts: dict[str, dict[str, int]] | None = None,
    org_review: str | None = None, org_review_record: dict[str, Any] | None = None,
    funnel: str | None = None, accounts_backup: str | None = None, tests: Any = None,
    search_detail: str | None = None, index_sample: str | None = None,
    downloads_prune: str | None = None, downloads_prune_record: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """status.json for the site's daily check. Every input may be missing: the
    status then says what is missing rather than failing to be written.

    search, views and indexnow_outcome are the outcomes the search database
    sync ("synced", "nothing to send" or "failed"; search_db.py), the audience roll-up
    ("rolled up", "no data", "no token" or "failed") and the IndexNow
    submission ("submitted <n> URLs", "rejected (<status>)", "rate limited",
    "failed" or "off") wrote; "not run" when the step did not run. So do
    search_console (the Search Console import: "imported <n> days", "up to
    date", "no credentials" or "failed") and views_report (the monthly
    audience report: "written", "not due", "waiting", "no data" or
    "failed"). They are reported beside the stages, not as stages, so a
    failed sync, roll-up, import, report or submission alerts without marking
    the data refresh failed.

    interest is the count of alert sign-ups the workflow read from the forms
    database (interest_counts), None when it was not read; interest_tried
    says the workflow asked. The status keeps only the outcome: "counted",
    "failed" (asked and not read, which adds a notice, never an item needing
    attention) or "not run". The counts themselves go to the monthly report
    in R2 (views_report.py), because this file is printed in the public run
    log and saved where the site's daily check reads it.

    intraday_lookup and intraday_prune are the outcomes of the same-day
    refresh's two nightly steps (intraday.py: the buyer lookup saved to R2,
    "saved"; the old rows deleted from the search database, "pruned"),
    "failed", or "not run". Recorded beside search_sync; a failed one adds a
    notice (INTRADAY_NOTICES), never an item needing attention, because
    neither changes what the site publishes. intraday_lookup_bytes is the
    size of the lookup the step saved (read_byte_count of the file the step
    writes after the upload). The status records it only beside "saved",
    null otherwise, so the field always describes the object this run put in
    R2; intraday_lookup stays the string it was, so nothing that reads it
    changes. The site's daily check flags a lookup over its bound.

    run_at is when the status was written, the run's end; run_started is
    when its stages started (the workflow's run_started.txt), in the same
    form, null when they never started. The gate counts a run as the day's
    by its start, so a run started by hand in the night is not the day's;
    the daily check names a night that started late.

    The resilience fields: steps (every workflow step's outcome, which the
    retry gate reads), restore (where the database came from), smoke (the
    check of the live site after the deploy), rollback and deploy_rolled_back
    (what was done about a broken deploy) and checks (the monthly expiry
    checks). A broken deploy marks the run not ok whether or not it was
    rolled back, so a retry trigger the same day deploys again.

    records is the records database sync's outcome (records_db.py: "synced",
    "nothing to send", "failed", or "no database" while wrangler.jsonc holds
    the placeholder id); "not run" when the step did not run. A failure is an
    item needing attention, as for the search sync; "no database" a notice.

    link_sample is the nightly link sample's outcome (link_sample.py: "checked
    N, M broken", "failed", or "not run"), link_sample_broken the links it
    found answering 404 or 410 (read_broken_links of its broken.json), each
    with its kind, record reference, address, status and whether this run
    found its record gone first, and link_sample_hosts the links that
    answered and broke, by kind and host (read_link_hosts).
    link_sample_gone is read from the database: the records found gone since
    the daily check last read a status (gone_since_check), by this run or an
    earlier one, drawn tonight or not. They make one notice, the daily
    check's email line, naming them without their addresses
    (LINK_GONE_NOTICE), so the status the check reads names each record
    once. A broken link is an item needing attention only where most of
    one kind's links to one host broke (resilience.scheme_item), and
    never marks the run not ok, since the site published what it should and
    a retry would find the same pages missing. A failed sample is a notice.

    org_review is the semi-monthly organization review's outcome ("saved",
    "failed", "no file", "not due"; "not run" when the step did not run) and
    org_review_record what org_review wrote (summary.json). On a due night it
    adds one notice, the daily check's email line (org_review_notice): the
    headline counts and the R2 object, or why there is none. Never an item
    needing attention: the review is for the operator, and the site is
    untouched by it.

    funnel is the outcome of saving the account funnel's record (funnel.py:
    "saved", "failed", or "not run"). Only the word: the figures stay in the
    private views/ prefix, because this file is printed in the public run
    log and its notices go to LAST_RUN.md. A failed save is a notice
    (FUNNEL_NOTICE), never an item needing attention.

    accounts_backup is the weekly export of the accounts database's outcome
    ("saved", "not due" on the six days that are not Sunday, "failed"; "not
    run" when the step did not run). A word, never a figure or a row. A
    failed one is an item needing attention (resilience.attention_items):
    the newest copy in R2 is then an earlier week's. It never marks the run
    not ok, so the retries never run a night again for it.

    tests is what the tests job decided (outcome.json, tests_outcome): the
    verdict, the checks that failed, main's commit and the commit the night
    ran. A "fallback" night is an item needing attention; "passed" and a
    night without the file say nothing. Like accounts_backup it never marks
    the run not ok: a fallback night that deployed is a finished night.

    search_detail is the import of Search Console's figures by page and by
    query (search_detail.py: "imported <n> days", "up to date", "no
    credentials", "failed") and index_sample the night's index sample
    (index_sample.py: "inspected <n>", "up to date", "no sample", "no
    credentials", "not permitted", "rate limited", "failed"); "not run" when
    the step did not run. Words only. A failed import, and an index sample
    refused, limited or failed, are each a notice, never an item needing
    attention: neither touches what the site publishes.

    A night whose database failed its check (verify_result db_ok false) and
    that deployed nothing says so on the checks' stage (DB_HELD_BACK before
    the check's own reasons): the run is not ok, so the retries run it
    again, and the next run restores the last good backup.

    A night on which the search or the records database was synced and
    tonight's pages did not go live (the deploy failed, or was rolled back)
    adds one notice, resilience.databases_ahead's words: the two databases
    are a night ahead of the pages until the next deploy. The item the
    failed deploy raises carries the same line (resilience.attention_items).

    downloads_prune is the outcome word of the prune of old download files
    (prune_downloads: "none stale", "<n> stale (reported)", "<n> deleted",
    "refused", "failed", "skipped"; "not run" when the step did not run) and
    downloads_prune_record the summary.json it wrote, whose notice (the
    stale files by name) joins the notices. Never in LAST_RUN.md's notices,
    which carry the word alone. "refused" is an item needing attention;
    nothing here changes ok."""
    stages: list[dict[str, Any]] = []
    notices: list[dict[str, str]] = []
    for name, result in steps.items():
        if result == "failure":
            stages.append({"source": f"workflow {name}", "ok": False, "detail": STEP_DETAIL.get(name, "the step failed")})
        elif result == "cancelled":
            stages.append({"source": f"workflow {name}", "ok": False, "detail": "the step was cancelled (the job's time limit?)"})
    conn = _readable(db)
    if conn is None:
        if steps.get("restore") != "failure":
            stages.append({"source": "database", "ok": False, "detail": "no database to read the run log from"})
    else:
        try:
            if started:
                rows = conn.execute(
                    "SELECT source, ok, detail FROM sources_log WHERE run_at >= ? ORDER BY id", (started,)
                ).fetchall()
                stages.extend({"source": s, "ok": bool(ok), "detail": (d or "")[:200]} for s, ok, d in rows)
                notices = _notices(conn, started)
            else:
                stages.append({"source": "pipeline", "ok": False, "detail": "the run never started its stages"})
        except sqlite3.Error as exc:
            stages.append({"source": "database", "ok": False, "detail": f"the run log cannot be read: {exc}"[:200]})
        finally:
            conn.close()
    if verify_result and verify_result.get("problems"):
        detail = "; ".join(verify_result["problems"])
        if verify_result.get("db_ok") is False and steps.get("deploy") != "success":
            detail = DB_HELD_BACK + detail
        stages.append({"source": "checks", "ok": False, "detail": detail[:200]})
    stamp = (now or datetime.now(timezone.utc)).isoformat(timespec="seconds")
    began = resilience._parse_iso(started)
    verdict = smoke.get("verdict") if isinstance(smoke, dict) else None
    verdict = verdict if verdict in resilience.VERDICTS else "not run"
    if verdict == "broken":
        rolled = rollback or "not run"
    else:
        rolled = "not needed"
    restored: dict[str, Any] = {"source": "not run"}
    if isinstance(restore_info, dict):
        restored = {"source": str(restore_info.get("source") or "unknown")}
        for key in ("weekly_key", "weekly_uploaded"):
            if restore_info.get(key):
                restored[key] = str(restore_info[key])
    intraday = {"intraday_lookup": intraday_lookup or "not run", "intraday_prune": intraday_prune or "not run"}
    saved_bytes = intraday_lookup_bytes if intraday["intraday_lookup"] == "saved" else None
    if not (isinstance(saved_bytes, int) and not isinstance(saved_bytes, bool) and saved_bytes >= 0):
        saved_bytes = None
    broken = [dict(b) for b in link_sample_broken or []][:BROKEN_KEPT]
    # One line in the daily check's email at most: the records found gone
    # since the last check when there are any (read from links_gone, so a run
    # that drew none of them or ran no sample still names them), else a sample
    # that did not finish. A record found before the last check is not named
    # again.
    gone_records = gone_since_check(db, now or datetime.now(timezone.utc))
    gone = gone_notice(gone_records)
    link_notices = ([{"source": "link_sample", "detail": gone}] if gone
                    else [{"source": "link_sample", "detail": LINK_FAILED_NOTICE}] if link_sample == "failed" else [])
    review_notice = org_review_notice(org_review, org_review_record)
    ahead = resilience.databases_ahead({"search_sync": search, "records_sync": records, "steps": steps,
                                        "deploy_rolled_back": rolled == "rolled back"})
    prune_notice = downloads_prune_notice(downloads_prune, downloads_prune_record)
    return {
        "run_at": stamp,
        # When the stages started, read by the gate and the daily check.
        "run_started": began.astimezone(timezone.utc).isoformat(timespec="seconds") if began else None,
        "stages": stages,
        "steps": dict(steps),
        # The site's daily check reads this field; the workflow's "Sync the
        # search database" step writes it (search_db.OUTCOME).
        "search_sync": search or "not run",
        # The records database's sync (records_db.OUTCOME), the analytics views' data.
        "records_sync": records or "not run",
        **intraday,
        # The bytes of the lookup saved tonight, beside intraday_lookup (the
        # daily check's bound reads it); null when none was saved.
        "intraday_lookup_bytes": saved_bytes,
        # The nightly link sample (link_sample.py): its outcome, the links that
        # answered 404 or 410, and by kind and host the links that answered and
        # broke, which the item for a changed address scheme reads.
        "link_sample": link_sample or "not run",
        "link_sample_broken": broken,
        "link_sample_gone": gone_records,
        "link_sample_hosts": link_hosts(link_sample_hosts),
        # The semi-monthly organization review's outcome; its counts are a notice on a due night.
        "organization_review": org_review or "not run",
        "views_rollup": views or "not run",
        "search_console": search_console or "not run",
        # Search Console by page and query, and the index sample: words only.
        "search_console_detail": search_detail or "not run",
        "index_sample": index_sample or "not run",
        "views_report": views_report or "not run",
        "indexnow": indexnow_outcome or "not run",
        "funnel": funnel or "not run",
        # The weekly export of the accounts database: an outcome word only.
        "accounts_backup": accounts_backup or "not run",
        # Which commit the night ran, and why (the tests job).
        "tests": tests_outcome(tests),
        # The prune of old download files in R2: an outcome word.
        "downloads_prune": downloads_prune or "not run",
        # Whether the alert sign-ups were counted, never the counts: the
        # monthly report in R2 carries them.
        "interest": "counted" if interest else "failed" if interest_tried else "not run",
        "restore": restored,
        "smoke": verdict,
        "smoke_detail": str(smoke.get("detail") or "")[:300] if isinstance(smoke, dict) else "",
        "version_before": version_before if version_before and resilience.UUID_RE.match(version_before) else None,
        "rollback": rolled,
        "deploy_rolled_back": rolled == "rolled back",
        "checks": checks if isinstance(checks, dict) else {"due": None, "items": [], "detail": "the checks did not run"},
        # Information that is not a failure (a buyer spelling no seed maps, a
        # file not published yet, a stage not built): LAST_RUN.md and the
        # daily check's email, never an item needing attention, and the run
        # stays ok.
        "notices": notices + ([{"source": "interest", "detail": INTEREST_NOTICE}] if interest_tried and not interest else [])
        + [{"source": name, "detail": text} for name, text in INTRADAY_NOTICES.items() if intraday[name] == "failed"]
        + ([{"source": "records_sync", "detail": RECORDS_NOTICE}] if records == "no database" else [])
        + link_notices
        + ([{"source": "smoke", "detail": SMOKE_NOTICE}] if verdict == "unverifiable" else [])
        + ([review_notice] if review_notice else [])
        + ([{"source": "funnel", "detail": FUNNEL_NOTICE}] if funnel == "failed" else [])
        + ([{"source": "search_console_detail", "detail": SEARCH_DETAIL_NOTICE}] if search_detail == "failed" else [])
        + ([{"source": "index_sample", "detail": INDEX_SAMPLE_NOTICES[index_sample]}]
           if index_sample in INDEX_SAMPLE_NOTICES else [])
        + ([{"source": "deploy", "detail": ahead}] if ahead else [])
        + ([{"source": resilience.PRUNE_SOURCE, "detail": prune_notice}] if prune_notice else []),
        "ok": all(s["ok"] for s in stages) and verdict != "broken",
    }


def _notices(conn: sqlite3.Connection, started: str) -> list[dict[str, str]]:
    """The run's notices from the log (a database from before the column has none)."""
    try:
        rows = conn.execute(
            "SELECT source, notice FROM sources_log WHERE run_at >= ? AND notice IS NOT NULL AND notice != '' ORDER BY id",
            (started,)).fetchall()
    except sqlite3.Error:
        return []
    # A stage may record several notices on one row, joined by " | ".
    return [{"source": s, "detail": part.strip()[:NOTICE_PART_MAX]} for s, n in rows
            for part in (n or "").split(" | ") if part.strip()]


# -- the semi-monthly organization review ------------------------------------


def data_date_of(db: Path, fallback: date | None = None) -> str:
    """The data date the export recorded (meta data_as_of), else fallback (UTC today). Read without writing:
    the database is the one the save step packs."""
    day = (fallback or datetime.now(timezone.utc).date()).isoformat()
    if not db.is_file():
        return day
    try:
        conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
        try:
            row = conn.execute("SELECT value FROM meta WHERE key = 'data_as_of'").fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return day
    value = str(row[0]) if row and row[0] else ""
    return value[:10] if re.match(r"^\d{4}-\d{2}-\d{2}", value) else day


def org_review_due(data_date: str) -> bool:
    """The day rule: the review goes to R2 on a data date whose day of the month is in ORG_REVIEW_DAYS."""
    try:
        return date.fromisoformat(data_date[:10]).day in ORG_REVIEW_DAYS
    except (TypeError, ValueError):
        return False


def org_review(db: Path, review: Path, out_dir: Path, *, data_date: str | None = None) -> dict[str, Any]:
    """Decide tonight's semi-monthly review and write what the workflow and the status read: summary.json (the
    data date, whether it is due, the R2 object, the review file's headline counts) and last_outcome.txt ("not
    due", "no file", or "failed" until the upload rewrites it "saved"). Returns the record."""
    day = data_date or data_date_of(db)
    due = org_review_due(day)
    counts = _read_json(str(review.with_name(ORG_REVIEW_SUMMARY)))
    record = {
        "data_date": day,
        "due": due,
        "object": ORG_REVIEW_OBJECT.format(date=day) if due else None,
        "file": review.is_file(),
        "summary": counts if isinstance(counts, dict) else None,
    }
    outcome = "not due" if not due else "failed" if record["file"] else "no file"
    out_dir.mkdir(parents=True, exist_ok=True)
    _write_json(out_dir / "summary.json", record)
    (out_dir / "last_outcome.txt").write_text(outcome + "\n", encoding="utf-8")
    return record


def _num(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def org_review_counts(summary: dict[str, Any] | None) -> str:
    """The headline counts in one line: the spelling groups (merged or not), the candidates by kind, the registry
    check's verdicts."""
    if not isinstance(summary, dict):
        return "no counts (the organizations stage wrote none tonight)"
    mode = str(summary.get("spelling_mode") or "unknown")
    groups, joined = _num(summary.get("spelling_groups")), _num(summary.get("spelling_joined"))
    merged = "merged" if mode == "on" else f"not merged (spelling rule {mode})"
    kinds = summary.get("candidates") if isinstance(summary.get("candidates"), dict) else {}
    candidates = ", ".join(f"{k} {_num(v)}" for k, v in kinds.items()) or "none"
    reg = summary.get("registry") if isinstance(summary.get("registry"), dict) else {}
    if reg.get("failed"):
        registry = "the registry check failed"
    else:
        registry = (f"registry check of {_num(reg.get('pairs'))} pairs: {_num(reg.get('same'))} same record, "
                    f"{_num(reg.get('different'))} different records ({_num(reg.get('different_merged'))} in a merged "
                    f"group), {_num(reg.get('unknown'))} unknown; {_num(reg.get('orgbook_searched'))} OrgBook searches"
                    + (" (stopped at a failure)" if reg.get("orgbook_failed") else ""))
    return (f"{groups} spelling groups {merged} ({joined} organizations joining another); candidates for the seed: "
            f"{candidates}; {registry}")


def org_review_notice(outcome: str | None, record: dict[str, Any] | None) -> dict[str, str] | None:
    """The daily check's email line for a due night (None on any other): the headline counts and the R2 object."""
    if outcome not in ("saved", "failed", "no file") or not isinstance(record, dict):
        return None
    day = str(record.get("data_date") or "")
    obj = str(record.get("object") or ORG_REVIEW_OBJECT.format(date=day))
    summary = record.get("summary") if isinstance(record.get("summary"), dict) else None
    if outcome == "saved":
        detail = f"semi-monthly review of {day}: {org_review_counts(summary)}; saved to R2 as {obj}"
    elif outcome == "failed":
        detail = f"the semi-monthly review of {day} was not saved to R2 as {obj}; {org_review_counts(summary)}"
    elif summary is not None and summary.get("listed") is False:
        detail = f"semi-monthly review of {day}: nothing to list tonight (no merge, group or candidate), so no file"
    else:
        detail = (f"the semi-monthly review of {day} is due, but the organizations stage wrote no review file "
                  "tonight; the next due night writes one")
    return {"source": "organization_review", "detail": detail[:NOTICE_PART_MAX]}


# -- alert sign-ups ---------------------------------------------------------


def interest_counts(data: Any) -> dict[str, int] | None:
    """{"n", "live"} from Wrangler's answer to the workflow's count query
    (`d1 execute --json`: a list holding one result, whose rows are
    [{"n": ..., "live": ...}]), or None when it is not that answer. SUM over
    no rows is null, so an empty table reads live 0."""
    if isinstance(data, list):
        data = data[0] if len(data) == 1 else None
    if not isinstance(data, dict) or data.get("success") is False:
        return None
    rows = data.get("results")
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        return None
    n, live = rows[0].get("n"), rows[0].get("live")
    if live is None and n == 0:
        live = 0
    if not all(isinstance(v, int) and not isinstance(v, bool) and v >= 0 for v in (n, live)) or live > n:
        return None
    return {"n": n, "live": live}


def read_interest(path: str | None) -> dict[str, int] | None:
    """The counts in the file the workflow's count step wrote, or None when it
    is missing or does not read. Anything Wrangler prints before its JSON is
    skipped."""
    try:
        text = _read(path)
    except OSError:
        return None
    if not text:
        return None
    starts = [i for i in (text.find("["), text.find("{")) if i >= 0]
    if not starts:
        return None
    try:
        data, _ = json.JSONDecoder().raw_decode(text, min(starts))
    except ValueError:
        return None
    return interest_counts(data)


def read_broken_links(path: str | None) -> list[dict[str, Any]]:
    """The broken links of the link sample's broken.json, each {kind, ref, url,
    status, first} with status 404 or 410 and first true only where the file
    says this run first found its record gone; [] when the file is missing or
    does not read. An entry of another shape is left out rather than passed on."""
    data = _read_json(path)
    entries = data.get("broken") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return []
    out: list[dict[str, Any]] = []
    for e in entries:
        if not isinstance(e, dict):
            continue
        kind, ref, url, status = e.get("kind"), e.get("ref"), e.get("url"), e.get("status")
        if (isinstance(kind, str) and isinstance(ref, str) and isinstance(url, str) and url.startswith("https://")
                and not isinstance(status, bool) and status in (404, 410)):
            out.append({"kind": kind[:40], "ref": ref[:200], "url": url[:500], "status": status,
                        "first": e.get("first") is True})
    return out[:BROKEN_KEPT]


def read_link_hosts(path: str | None) -> dict[str, dict[str, int]]:
    """The link sample's broken.json by_host: for each kind and host ("tender achatscanada.canada.ca"), the links
    that answered and the broken among them."""
    data = _read_json(path)
    return link_hosts(data.get("by_host") if isinstance(data, dict) else None)


def link_hosts(raw: Any) -> dict[str, dict[str, int]]:
    """by_host kept only where it reads: a short name, two counts that are whole numbers, broken within answered."""
    out: dict[str, dict[str, int]] = {}
    if not isinstance(raw, dict):
        return out
    for name, counts in raw.items():
        if not (isinstance(name, str) and 0 < len(name) <= 100 and isinstance(counts, dict)):
            continue
        answered, broken = counts.get("answered"), counts.get("broken")
        if all(isinstance(n, int) and not isinstance(n, bool) for n in (answered, broken)) and 0 <= broken <= answered:
            out[name] = {"answered": answered, "broken": broken}
    return out


def check_window_start(now: datetime) -> datetime:
    """The last daily check at or before now (config.DAILY_CHECK_HOUR_UTC): the start of the window whose gone
    records the next check's email names."""
    now = now.astimezone(timezone.utc) if now.tzinfo else now.replace(tzinfo=timezone.utc)
    start = now.replace(hour=config.DAILY_CHECK_HOUR_UTC, minute=0, second=0, microsecond=0)
    return start if start <= now else start - timedelta(days=1)


def gone_since_check(db: Path, now: datetime) -> list[dict[str, str]]:
    """The records links_gone holds as found gone since the last daily check (found_at, an ISO time in UTC),
    oldest first, at most BROKEN_KEPT, each {kind, ref}. Every status written until the next check names them,
    so the status that check reads does, whichever run wrote it and whatever its sample drew; a record found
    before the last check is in an email already. Read without writing; [] when the database or the table
    cannot be read."""
    if not db.is_file():
        return []
    since = check_window_start(now).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
        try:
            rows = conn.execute("SELECT kind, record_ref FROM links_gone WHERE found_at >= ? "
                                "ORDER BY found_at, kind, record_ref LIMIT ?", (since, BROKEN_KEPT + 1)).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return []
    return [{"kind": str(k)[:40], "ref": str(r)[:200]} for k, r in rows][:BROKEN_KEPT]


def gone_notice(gone: list[dict[str, Any]]) -> str | None:
    """LINK_GONE_NOTICE naming each record found gone since the last daily check (gone_since_check) by its kind and
    reference, at most GONE_NAMED; None when there is none. Never an address: the line goes to an email, and the
    address no longer answers."""
    named: list[str] = []
    for g in gone:
        name = f"{g.get('kind')} {g.get('ref')}"
        if name not in named:
            named.append(name)
    if not named:
        return None
    rest = len(named) - GONE_NAMED
    more = f"; and {rest} more in status.json (link_sample_gone)" if rest > 0 else ""
    return LINK_GONE_NOTICE.format(named="; ".join(named[:GONE_NAMED]) + more)


def tests_outcome(data: Any) -> dict[str, Any]:
    """status.json's tests from the outcome.json the refresh writes: the
    verdict (TESTS_VERDICTS, else "not run"), the failed checks by their
    names in resilience.TEST_CHECKS (outcome.json carries them comma-joined),
    and main's commit and the commit the night ran, each a 40-character
    commit or null. Anything else in the file is left out."""
    if not isinstance(data, dict) or data.get("verdict") not in TESTS_VERDICTS:
        return {"verdict": "not run", "failed": [], "main": None, "ran": None}

    def commit(value: Any) -> str | None:
        return value if isinstance(value, str) and resilience.COMMIT_RE.fullmatch(value) else None

    failed = data.get("failed")
    names = failed.split(",") if isinstance(failed, str) else []
    return {
        "verdict": data["verdict"],
        "failed": [n for n in resilience.TEST_CHECKS if n in names],
        "main": commit(data.get("main")),
        "ran": commit(data.get("ran")),
    }


def read_byte_count(path: str | None) -> int | None:
    """The size the lookup step wrote after its upload (`wc -c`: digits, maybe
    padded), or None when the file is missing or holds anything else."""
    try:
        text = _read(path)
    except (OSError, UnicodeDecodeError):
        return None
    return int(text) if text and text.isascii() and text.isdigit() else None


# -- old download files in R2 (prune-downloads) -------------------------------
#
# The nightly puts each public CSV file under downloads/ and nothing else ever
# removes one. The yearly files' names change over time (a -3 part a year no
# longer needs, an after-<year> file whose year moved), so a file tonight's
# export no longer writes stays in R2 and stays downloadable through the site,
# stale data shown as current. A removal cannot be undone, so the prune
# shipped reporting only until a night's report named exactly the files a
# listing of the bucket had found (the nightly of 2026-11-21: the 21 awards
# files left by the first two nights), and it removes since, on the
# operator's approval of 2026-11-20.

# "delete": remove each stale object, behind the three checks prune_downloads
# describes (the value shipped since 2026-11-21). "report": name the stale
# files in a notice and delete nothing. Any other value deletes nothing.
PRUNE_MODE = "delete"
DOWNLOADS_PREFIX = "downloads/"
# The other prefix the site's download route serves (site/src/index.tsx
# downloadAllowed); nothing in the repository writes it. Counted for the
# report, never touched.
MIRROR_PREFIX = "mirror/"
# The yearly names the site serves, as site/src/pages/data.tsx writes
# YEARLY_DOWNLOAD (written out here because this module loads only the
# standard library; test_downloads_prune holds the two equal). Matched whole.
YEARLY_DOWNLOAD_RE = re.compile(
    r"^(awards|history|contracts|grants)-(?:[0-9]{4}|before-[0-9]{4}|after-[0-9]{4}|undated)(?:-[2-9])?\.csv$")
# The checksum file the export writes last (export.SUMS); the upload sends it with the CSV files.
DOWNLOAD_SUMS = "SHA256SUMS"
# More stale objects than this in one night is a fault (a broken export, a
# renamed set of files), never a cleanup: the prune refuses. 30, because the
# bucket held 21 stale files when this was written (the awards of 1996 to
# 2011 and of five later years, left by the first two nights), and a whole
# export writes 84 yearly files, so a renamed set would be far past it.
PRUNE_CAP = 30
# Fewer yearly files than this in tonight's upload says the export is broken:
# a whole export writes one a year for each of four sources, from 2004, 2005,
# 2009 and 2012 (export.FIRST_YEAR). The prune refuses.
PRUNE_FLOOR = 30
# The notice names at most this many stale files, then "and N others".
PRUNE_NAMED = 10
PRUNE_OUTCOME = "last_outcome.txt"
PRUNE_SUMMARY = "summary.json"
# The notice for a prune that wrote "failed" and no record of its own (a fault before it finished).
PRUNE_FAILED_NOTICE = "the check of old download files in R2 did not finish; nothing was deleted"
# Notices LAST_RUN.md leaves out: it carries the prune's outcome word on a line of its own, never file names.
NOT_IN_LAST_RUN = (resilience.PRUNE_SOURCE,)


def uploaded_names(csv_dir: Path) -> set[str]:
    """The names the upload step sent from the export's CSV folder, picked as
    its loop picks them: every *.csv file (not a hidden one, which the shell's
    glob leaves out) and SHA256SUMS. Empty when the folder is missing."""
    if not csv_dir.is_dir():
        return set()
    names = {p.name for p in csv_dir.iterdir()
             if p.name.endswith(".csv") and not p.name.startswith(".") and p.is_file()}
    if (csv_dir / DOWNLOAD_SUMS).is_file():
        names.add(DOWNLOAD_SUMS)
    return names


def stale_downloads(keys: Any, tonight: set[str]) -> list[str]:
    """The stale names, sorted: a key exactly downloads/<name>, <name> a yearly
    file the site serves, and not a name tonight's upload sent. Nothing else is
    ever stale: not SHA256SUMS, not the other files, not a key outside
    downloads/ or with a further slash."""
    stale: set[str] = set()
    for key in keys or []:
        if not isinstance(key, str) or not key.startswith(DOWNLOADS_PREFIX):
            continue
        name = key[len(DOWNLOADS_PREFIX):]
        if "/" not in name and YEARLY_DOWNLOAD_RE.fullmatch(name) and name not in tonight:
            stale.add(name)
    return sorted(stale)


def _named(names: list[str]) -> str:
    rest = len(names) - PRUNE_NAMED
    shown = ", ".join(names[:PRUNE_NAMED])
    return f"{shown} and {rest} other{'s' if rest != 1 else ''}" if rest > 0 else shown


def _files(n: int) -> str:
    return f"{n} yearly file{'s' if n != 1 else ''}"


def prune_downloads(r2: resilience.R2Rest | None, csv_dir: Path, upload_outcome: str | None, *,
                    mode: str | None = None, save_db: str | None = None) -> dict[str, Any]:
    """Compare the objects under downloads/ with the files tonight's upload
    sent (uploaded_names of the export's CSV folder) and act by mode
    (PRUNE_MODE by default). Returns the record the status reads: outcome,
    mode, notice (None when there is nothing to say), stale, deleted,
    not_deleted, mirror_objects (the count under mirror/, or None when it was
    not read).

    Outcomes: "skipped" (the upload did not save every file: nothing is
    listed); "refused" (tonight's set is empty, lacks SHA256SUMS or holds
    fewer than PRUNE_FLOOR yearly files, or more than PRUNE_CAP objects are
    stale: nothing is deleted); "failed" (no token, or the listing failed or
    was cut short: nothing is deleted); "none stale"; in report mode "<n>
    stale (reported)"; in delete mode "<n> deleted", with ", <m> not deleted"
    when a removal failed (the others still go). Never raises; a message
    from R2 never carries the token (R2Rest scrubs it).

    THE DATABASE AND ITS BACKUPS ARE KEPT FROM A REMOVAL THREE WAYS, each
    apart from the others. (1) What may be chosen, and when: only a yearly
    file directly under downloads/ that tonight did not send
    (stale_downloads), at most PRUNE_CAP, and in delete mode only on a
    night whose database save succeeded (save_db, the save step's outcome)
    with the nightly backup seen whole in the bucket; otherwise "refused".
    (2) What the removal call sends: R2Rest.delete_download checks the key
    itself and refuses any that is not such a file or that holds a mark of
    a database, a backup or another prefix; no other removal exists.
    (3) What the bucket holds: every object is recorded before the first
    removal and compared after the last (resilience.inventory,
    changed_objects); an object gone or changed that the prune did not name
    is the outcome "alarm", an item needing attention."""
    deleting = (PRUNE_MODE if mode is None else mode) == "delete"
    record: dict[str, Any] = {"outcome": "failed", "mode": "delete" if deleting else "report", "notice": None,
                              "stale": [], "deleted": [], "not_deleted": [], "mirror_objects": None,
                              "objects_checked": None}
    try:
        _prune(record, r2, csv_dir, upload_outcome, deleting, save_db)
    except Exception as exc:
        done = len(record["deleted"])
        record.update(outcome="failed", notice=(f"the check stopped on a fault ({type(exc).__name__}); "
                                                + (f"{_files(done)} had been deleted: {_named(record['deleted'])}"
                                                   if done else "nothing was deleted")))
    if record["notice"]:
        record["notice"] = record["notice"][:NOTICE_PART_MAX]
    return record


def _prune(record: dict[str, Any], r2: resilience.R2Rest | None, csv_dir: Path, upload_outcome: str | None,
           deleting: bool, save_db: str | None = None) -> None:
    if upload_outcome != "success":
        record["outcome"] = "skipped"
        return
    tonight = uploaded_names(csv_dir)
    yearly = [n for n in tonight if YEARLY_DOWNLOAD_RE.fullmatch(n)]
    if not tonight:
        why = "tonight's upload sent no file"
    elif DOWNLOAD_SUMS not in tonight:
        why = f"tonight's upload sent no {DOWNLOAD_SUMS}, which the export writes last"
    elif len(yearly) < PRUNE_FLOOR:
        why = f"tonight's upload sent {_files(len(yearly))}, fewer than the {PRUNE_FLOOR} a whole export writes"
    else:
        why = None
    if why:
        record.update(outcome="refused", notice=f"refused, nothing deleted: {why}")
        return
    if r2 is None:
        record["notice"] = "no token to list the bucket with; nothing was deleted"
        return
    try:
        keys = [o.get("key") for o in r2.list(DOWNLOADS_PREFIX, whole=True)]
    except resilience.R2Error as exc:
        record["notice"] = f"the listing of {DOWNLOADS_PREFIX} failed, so nothing was deleted ({exc})"
        return
    stale = stale_downloads(keys, tonight)
    record["stale"] = stale
    try:
        record["mirror_objects"] = sum(1 for o in r2.list(MIRROR_PREFIX, whole=True)
                                       if isinstance(o.get("key"), str) and o["key"].startswith(MIRROR_PREFIX))
        n = record["mirror_objects"]
        mirror = f"{n} object{'s' if n != 1 else ''} under {MIRROR_PREFIX} (never touched)"
    except resilience.R2Error:
        mirror = f"the objects under {MIRROR_PREFIX} could not be counted"
    found = f"{_files(len(stale))} under {DOWNLOADS_PREFIX} that tonight's export no longer writes"
    if len(stale) > PRUNE_CAP:
        record.update(outcome="refused", notice=(f"refused, nothing deleted: {found}, more than the {PRUNE_CAP} one "
                                                 f"night may remove: {_named(stale)}; {mirror}"))
        return
    if not deleting:
        if stale:
            record.update(outcome=f"{len(stale)} stale (reported)",
                          notice=f"report only, nothing deleted: {found}: {_named(stale)}; {mirror}")
        else:
            record.update(outcome="none stale",
                          notice=(f"report only, nothing deleted: no yearly file under {DOWNLOADS_PREFIX} that "
                                  f"tonight's export no longer writes; {mirror}"))
        return
    if not stale:
        record["outcome"] = "none stale"
        return
    # Before any removal. A fresh backup first: nothing is removed on a night whose database was not saved.
    if save_db != "success":
        record.update(outcome="refused", notice=(
            f"refused, nothing deleted: tonight's database was not saved to R2 (the save step: "
            f"{save_db or 'not run'}), and a removal waits for a night with a fresh backup; {found}: {_named(stale)}"))
        return
    # Then the whole bucket as it stands, and the backup seen in it.
    try:
        before = resilience.inventory(r2.list("", whole=True))
    except resilience.R2Error as exc:
        record["notice"] = f"the bucket could not be listed before the removal, so nothing was deleted ({exc})"
        return
    missing = resilience.backup_missing(before, BACKUP, PARTS_SUFFIX)
    if missing:
        record.update(outcome="refused", notice=(
            f"refused, nothing deleted: the database backup was not seen whole in the bucket ({missing}); "
            f"{found}: {_named(stale)}"))
        return
    record["objects_checked"] = len(before) - len(stale)
    for name in stale:
        try:
            r2.delete_download(DOWNLOADS_PREFIX + name)
            record["deleted"].append(name)
        except resilience.R2Error as exc:
            record["not_deleted"].append(name)
            log.warning("prune-downloads: %s", exc)
    done, left = record["deleted"], record["not_deleted"]
    record["outcome"] = f"{len(done)} deleted" + (f", {len(left)} not deleted" if left else "")
    parts = [f"deleted {_files(len(done))} under {DOWNLOADS_PREFIX} that tonight's export no longer writes: "
             f"{_named(done)}"] if done else []
    if left:
        parts.append(f"not deleted, the removal failed (the next run tries again): {_named(left)}")
    # After the last removal: the bucket must be what it was, less the files named.
    try:
        after = resilience.inventory(r2.list("", whole=True))
        changed = resilience.changed_objects(before, after, {DOWNLOADS_PREFIX + n for n in done})
        trouble = (f"{len(changed)} other object{'s' if len(changed) != 1 else ''} gone or changed: "
                   f"{_named(changed)}") if changed else None
    except resilience.R2Error as exc:
        trouble = f"the bucket could not be listed after the removal ({exc})"
    if trouble:
        record["outcome"] = resilience.PRUNE_ALARM
        record["notice"] = "; ".join([f"ALARM, the bucket is not as it was less the files removed: {trouble}"] + parts + [mirror])
        return
    parts.append(f"the {record['objects_checked']} other objects in the bucket, the database backup among them, "
                 "are as they were")
    record["notice"] = "; ".join(parts + [mirror])


def downloads_prune_notice(outcome: str | None, record: Any) -> str | None:
    """The notice for the run status: the record's own when it describes this
    outcome, PRUNE_FAILED_NOTICE for "failed" without one, else None."""
    if not outcome:
        return None
    if isinstance(record, dict) and record.get("outcome") == outcome:
        notice = record.get("notice")
        return notice[:NOTICE_PART_MAX] if isinstance(notice, str) and notice else None
    return PRUNE_FAILED_NOTICE if outcome == "failed" else None


# -- pack -------------------------------------------------------------------

# Only plain secondary indexes: a primary key or a UNIQUE constraint is part of
# the table and stays. A commented-out line never matches.
INDEX_RE = re.compile(r'^\s*CREATE\s+INDEX\s+IF\s+NOT\s+EXISTS\s+"?(\w+)"?', re.IGNORECASE | re.MULTILINE)


def schema_indexes(schema_path: Path | None = None) -> list[str]:
    """Names of the secondary indexes schema.sql creates."""
    return INDEX_RE.findall((schema_path or config.SCHEMA_PATH).read_text(encoding="utf-8"))


def _mib(n: int) -> str:
    return f"{n / (1024 * 1024):.1f} MiB"


def pack(db: Path, out: Path, part_mib: float = PART_MIB,
         schema_path: Path | None = None) -> tuple[bool, str, dict[str, int]]:
    """Write the backup the save step uploads. Returns (ok, message, sizes in bytes).

    out is the whole gzip (kept for the weekly snapshot, never uploaded as
    one file); beside it go its parts, out.000, out.001, ..., and the
    manifest out.parts, which are what the save step uploads.

    Why not gzip the file as it is: about a fifth of it is the secondary
    indexes, which db.connect rebuilds from schema.sql whenever a restored
    copy is opened. And a step killed at its time limit can leave committed
    rows in the write-ahead log beside the file, which a gzip of the file
    alone would lose; VACUUM INTO reads them. The copy is checked before it
    is compressed, so a backup that would not open is never uploaded.
    """
    sizes: dict[str, int] = {}
    src = _readable(db)
    if src is None:
        return False, f"{db} is missing or empty; nothing to pack", sizes
    sizes["db"] = db.stat().st_size
    wal = Path(f"{db}-wal")
    sizes["wal"] = wal.stat().st_size if wal.exists() else 0
    out.parent.mkdir(parents=True, exist_ok=True)
    copy = out.with_name(out.name + ".copy.sqlite")
    partial = out.with_name(out.name + ".partial")
    for leftover in (copy, Path(f"{copy}-journal"), partial):
        leftover.unlink(missing_ok=True)
    names: list[str] = []
    try:
        try:
            src.execute("VACUUM INTO ?", (str(copy),))
        finally:
            src.close()
        conn = sqlite3.connect(str(copy))
        try:
            # Rollback journal, so every change below lands in the one file
            # that is compressed.
            conn.execute("PRAGMA journal_mode = DELETE")
            indexes = schema_indexes(schema_path)
            for name in indexes:
                conn.execute(f'DROP INDEX IF EXISTS "{name}"')
            conn.commit()
            conn.execute("VACUUM")
            result = [r[0] for r in conn.execute("PRAGMA quick_check")]
        finally:
            conn.close()
        if result != ["ok"]:
            return False, f"the packed copy failed its integrity check: {'; '.join(result)[:200]}", sizes
        sizes["copy"] = copy.stat().st_size
        with copy.open("rb") as fin, gzip.open(partial, "wb", compresslevel=6) as fout:
            shutil.copyfileobj(fin, fout, 1 << 20)
        sizes["gz"] = partial.stat().st_size
        partial.replace(out)
        names = split_parts(out, out.parent, out.name, max(int(part_mib * 1024 * 1024), 1))
    except (sqlite3.Error, OSError, ValueError) as exc:
        partial.unlink(missing_ok=True)
        return False, f"the database could not be packed: {exc}"[:300], sizes
    finally:
        copy.unlink(missing_ok=True)
        Path(f"{copy}-journal").unlink(missing_ok=True)
    sizes["parts"] = len(names)
    summary = (f"{db.name} {_mib(sizes['db'])} (write-ahead log {_mib(sizes['wal'])}), copy without its "
               f"{len(indexes)} secondary indexes {_mib(sizes['copy'])}, {out.name} {_mib(sizes['gz'])} "
               f"in {len(names)} part{'s' if len(names) != 1 else ''} of at most {part_mib:g} MiB")
    return True, summary, sizes


def prev_set(folder: Path, out_dir: Path, part_mib: float = PART_MIB) -> list[str]:
    """The backup the run restored from (folder/BACKUP, whole: the restore
    joined its parts there) as the previous backup's set in out_dir.
    Raises OSError when it is not there."""
    src = folder / BACKUP
    if not src.is_file() or src.stat().st_size == 0:
        raise OSError(f"{src} is missing or empty")
    return split_parts(src, out_dir, PREVIOUS, max(int(part_mib * 1024 * 1024), 1))


# -- command line -----------------------------------------------------------


def _read(path: str | None) -> str | None:
    if not path or not Path(path).exists():
        return None
    return Path(path).read_text(encoding="utf-8").strip() or None


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=1), encoding="utf-8")


def _read_json(path: str | None) -> Any:
    """A JSON file the workflow left, or None when it is missing or unreadable."""
    try:
        text = _read(path)
        return json.loads(text) if text else None
    except (OSError, ValueError):
        return None


def _output(**pairs: str) -> None:
    """Step outputs for the workflow's conditions, when run inside one."""
    target = os.environ.get("GITHUB_OUTPUT")
    if not target:
        return
    with open(target, "a", encoding="utf-8") as fh:
        for name, value in pairs.items():
            fh.write(f"{name}={value}\n")


def _session() -> Any:
    import requests
    return requests.Session()


def _weekly_source(bucket: str) -> resilience.R2Rest | None:
    """The weekly snapshots, readable when the run's token is in the
    environment (always in the workflow; seldom on a dev machine)."""
    token = (os.environ.get("CLOUDFLARE_API_TOKEN") or "").strip()
    account = (os.environ.get("CLOUDFLARE_ACCOUNT_ID") or "").strip()
    if not token or not account:
        return None
    try:
        return resilience.R2Rest(_session(), account, token, bucket)
    except Exception as exc:
        log.warning("restore: the weekly snapshots cannot be read (%s)", type(exc).__name__)
        return None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="awardwatch_pipeline.nightly")
    sub = parser.add_subparsers(dest="command", required=True)
    r = sub.add_parser("restore")
    r.add_argument("--dir", required=True, help="folder holding the downloads and their .exit and .log files")
    r.add_argument("--db", required=True)
    r.add_argument("--out", required=True, help="where to write the restore record (source, counts)")
    r.add_argument("--bucket", default=os.environ.get("BUCKET") or resilience.DATA_BUCKET,
                   help=f"the R2 bucket holding backups/weekly/ (default $BUCKET, else {resilience.DATA_BUCKET})")
    v = sub.add_parser("verify")
    v.add_argument("--db", required=True)
    v.add_argument("--static", required=True)
    v.add_argument("--started-file", default=None)
    v.add_argument("--restore", default=None, help="the restore record, for the counts before the run")
    v.add_argument("--out", required=True)
    s = sub.add_parser("status")
    s.add_argument("--db", required=True)
    s.add_argument("--started-file", default=None)
    s.add_argument("--verify", default=None)
    s.add_argument("--search-outcome", default=None, help="the search database sync's outcome file")
    s.add_argument("--records-outcome", default=None, help="the records database sync's outcome file")
    s.add_argument("--intraday-lookup-outcome", default=None, help="the same-day refresh lookup's outcome file")
    s.add_argument("--intraday-lookup-bytes", default=None, help="the file holding the saved lookup's size in bytes")
    s.add_argument("--intraday-prune-outcome", default=None, help="the same-day refresh prune's outcome file")
    s.add_argument("--link-sample-outcome", default=None, help="the link sample's outcome file")
    s.add_argument("--link-sample-broken", default=None, help="the link sample's broken.json")
    s.add_argument("--org-review-outcome", default=None, help="the semi-monthly organization review's outcome file")
    s.add_argument("--org-review-summary", default=None, help="the summary.json org-review wrote")
    s.add_argument("--views-outcome", default=None, help="the audience roll-up's outcome file")
    s.add_argument("--indexnow-outcome", default=None, help="the IndexNow submission's outcome file")
    s.add_argument("--search-console-outcome", default=None, help="the Search Console import's outcome file")
    s.add_argument("--search-detail-outcome", default=None,
                   help="the outcome file of Search Console's figures by page and query")
    s.add_argument("--index-sample-outcome", default=None, help="the index sample's outcome file")
    s.add_argument("--views-report-outcome", default=None, help="the monthly audience report's outcome file")
    s.add_argument("--interest", default=None,
                   help="Wrangler's JSON answer to the count of alert sign-ups (the status keeps whether it read)")
    s.add_argument("--funnel-outcome", default=None, help="the account funnel save's outcome file (a word, no figure)")
    s.add_argument("--accounts-backup-outcome", default=None,
                   help="the weekly export of the accounts database's outcome file (a word)")
    s.add_argument("--tests", default=None, help="the outcome.json of the tests job's decision")
    s.add_argument("--downloads-prune-outcome", default=None,
                   help="the prune of old download files' outcome file (a word)")
    s.add_argument("--downloads-prune-summary", default=None, help="the summary.json prune-downloads wrote")
    s.add_argument("--restore", default=None, help="the restore record")
    s.add_argument("--smoke", default=None, help="the smoke test's result file")
    s.add_argument("--rollback-outcome", default=None, help="the rollback step's outcome file")
    s.add_argument("--version-before", default=None, help="the file holding the version live before the deploy")
    s.add_argument("--checks", default=None, help="the expiry checks' result file")
    s.add_argument("--step", action="append", default=[], help="name=outcome of a workflow step")
    s.add_argument("--out", required=True)
    pk = sub.add_parser("pack")
    pk.add_argument("--db", required=True)
    pk.add_argument("--out", required=True, help="the gzip to write; its parts and manifest go beside it")
    pk.add_argument("--part-mib", type=float, default=PART_MIB,
                    help=f"the largest part, in MiB (default {PART_MIB}; Wrangler refuses one upload above 300)")
    ps = sub.add_parser("prev-set", help="re-split the restored backup as the previous backup's parts")
    ps.add_argument("--dir", required=True, help="the restore folder, holding the whole awardwatch.sqlite.gz")
    ps.add_argument("--out-dir", required=True, help="where the previous set's parts and manifest are written")
    ps.add_argument("--part-mib", type=float, default=PART_MIB)
    sp = sub.add_parser("split", help="split a gzip into a named set of parts and its manifest")
    sp.add_argument("--src", required=True)
    sp.add_argument("--base", required=True, help="the set's name (its parts are <base>.000 ...)")
    sp.add_argument("--out-dir", required=True)
    sp.add_argument("--part-mib", type=float, default=PART_MIB)
    jn = sub.add_parser("join", help="join a named set of parts into one file, checking each part's hash")
    jn.add_argument("--dir", required=True, help="the folder holding <base>.parts and the parts it lists")
    jn.add_argument("--base", required=True, help="the set's name (its manifest is <base>.parts)")
    jn.add_argument("--out", required=True, help="the joined file, written only when every part matches its hash")
    g = sub.add_parser("gate", help="skip=true before 12:00 UTC or when today's run already finished clean")
    g.add_argument("--status", required=True, help="status.json as downloaded from R2 (may be missing)")
    g.add_argument("--now", required=True, help="the runner's clock, an ISO time in UTC (date -u +%%Y-%%m-%%dT%%H:%%M:%%SZ)")
    lv = sub.add_parser("live-version", help="the Worker version serving traffic, from Wrangler's JSON")
    lv.add_argument("--file", required=True, help="the output of `wrangler deployments status --json`")
    lv.add_argument("--out", default=None, help="write the version id here as well")
    lc = sub.add_parser("live-commit", help="the commit a Worker version was deployed from, from Wrangler's JSON")
    lc.add_argument("--file", required=True, help="the output of `wrangler versions view <version id> --json`")
    sm = sub.add_parser("smoke", help="check the live site after a deploy")
    sm.add_argument("--base-url", required=True)
    sm.add_argument("--data-date", default=None, help="the data date the home and data pages must show")
    sm.add_argument("--stats", default=None, help="stats.json: the data date when --data-date is not given, "
                                                   "and the organization whose profile is fetched")
    sm.add_argument("--out", required=True)
    sm.add_argument("--settle", type=float, default=resilience.SMOKE_SETTLE_S,
                    help="seconds to wait before the first request")
    orv = sub.add_parser("org-review", help="the semi-monthly organization review: print the R2 object to put "
                                            "the review file under when one is due tonight, nothing otherwise")
    orv.add_argument("--db", required=True, help="tonight's database, for the data date (meta data_as_of)")
    orv.add_argument("--review", required=True, help="the merges review file (data/out/review/organization-merges.txt)")
    orv.add_argument("--out-dir", required=True, help="where summary.json and last_outcome.txt are written")
    orv.add_argument("--data-date", default=None, help="YYYY-MM-DD (default: the database's data date, else UTC today)")
    ck = sub.add_parser("checks", help="the monthly expiry checks (the first day of a month, UTC)")
    ck.add_argument("--today", required=True, help="today's UTC date, YYYY-MM-DD")
    ck.add_argument("--domain", default=resilience.domain_of(config.SITE_URL),
                    help="the domain whose registrar record is read (default: the site's host)")
    ck.add_argument("--out", required=True)
    bc = sub.add_parser("site-bundle-check", help="prove an unpacked static.tar.gz is what the live site serves")
    bc.add_argument("--bundle", required=True, help="the unpacked archive's static folder (stats.json at its top)")
    bc.add_argument("--base-url", required=True, help="the live site, whose /data/ files are fetched")
    bc.add_argument("--saved-stats", default=None,
                    help="stats.json as saved from the live site before the deploy; the archive's copy must match it too")
    bc.add_argument("--keep-live-stats", default=None,
                    help="write the live stats.json bytes here, only when every comparison matched")
    bc.add_argument("--title", default="Data files compared", help="the heading of the run summary's table")
    bc.add_argument("--retry-after", type=float, default=resilience.BUNDLE_RETRY_S,
                    help="seconds before a file the site did not answer 200 for is fetched again")
    at = sub.add_parser("attention", help="list the items needing attention; exit 1 when there are any")
    at.add_argument("--status", required=True)
    at.add_argument("--run-url", required=True)
    at.add_argument("--out-dir", required=True, help="where the issue's texts are written")
    nt = sub.add_parser("notices", help="print the run's notices as a section for LAST_RUN.md")
    nt.add_argument("--status", required=True)
    ix = sub.add_parser("indexnow", help="send the pages changed since the run's start to IndexNow")
    ix.add_argument("--db", required=True)
    ix.add_argument("--since", required=True,
                    help="the run's start, an ISO time in UTC (the workflow's data/out/run_started.txt)")
    ix.add_argument("--site-url", default=config.SITE_URL, help="the live site (default $AWARDWATCH_SITE_URL)")
    ix.add_argument("--out-dir", default=None,
                    help="where last_outcome.txt and urls.txt are written (default data/out/indexnow)")
    ix.add_argument("--dry-run", action="store_true", help="select and list the URLs, send nothing")
    # The audience counts (views_rollup.py, docs/search-engines.md section 6):
    # the days Analytics Engine still holds and summary.csv lacks, as files
    # the workflow uploads to R2. Needs CLOUDFLARE_ANALYTICS_TOKEN and
    # CLOUDFLARE_ACCOUNT_ID; without the token it does nothing.
    rv = sub.add_parser("rollup-views", help="save the audience counts of finished UTC days as CSV files")
    rv.add_argument("--out", default=None,
                    help="folder holding summary.csv; the day files go beside it (default data/out/views)")
    rv.add_argument("--day", default=None,
                    help="roll up this UTC day only (YYYY-MM-DD, within the last 90 days); default: every day due")
    rv.add_argument("--stats", default=None,
                    help="tonight's stats.json, for the organization and record counts (default data/out/static/stats.json)")
    # Search Console's figures (search_console.py, docs/search-engines.md
    # section 6): every final day after the newest in search_console.csv.
    # Needs GSC_SERVICE_ACCOUNT_JSON; without it the outcome is "no credentials".
    # Then, beside it, the days' top pages and queries (search_detail.py) and
    # the night's index sample (index_sample.py), each with its own outcome.
    gs = sub.add_parser("import-search-console", help="append Search Console's daily figures to search_console.csv")
    gs.add_argument("--out", default=None,
                    help="folder holding search_console.csv, search_pages.csv, search_queries.csv and "
                         "index_sample.csv; outcome.txt, detail_outcome.txt and index_outcome.txt go beside them "
                         "(default data/out/search_console)")
    gs.add_argument("--static", default=None, help="tonight's export, for the index sample (default data/out/static)")
    gs.add_argument("--db", default=None, help="the pipeline's database; accepted and not read since 2026-11-22 "
                                               "(the index sample took its published contracts from it)")
    # The monthly audience report (views_report.py), from the files in R2.
    vp = sub.add_parser("views-report", help="write the audience report of a finished UTC month")
    vp.add_argument("--month", default=None, help="YYYY-MM (default: the month before today, UTC)")
    vp.add_argument("--summary", required=True, help="views/summary.csv as downloaded from R2")
    vp.add_argument("--search", default=None, help="views/search_console.csv as downloaded from R2, when it exists")
    vp.add_argument("--funnel", default=None,
                    help="the account funnel's record (the workflow passes the one its funnel step left on the "
                         "runner), when it exists")
    vp.add_argument("--search-pages", default=None, help="views/search_pages.csv as downloaded from R2, when it exists")
    vp.add_argument("--search-queries", default=None,
                    help="views/search_queries.csv as downloaded from R2, when it exists")
    vp.add_argument("--index-sample", default=None, help="views/index_sample.csv as downloaded from R2, when it exists")
    vp.add_argument("--out", required=True,
                    help="folder for report-<month>.md, summary_line.txt, month_line.txt and outcome.txt")
    vp.add_argument("--today", default=None, help="YYYY-MM-DD (default: today, UTC)")
    vp.add_argument("--interest", default=None, help="Wrangler's JSON answer to the count of alert sign-ups, when read")
    # The month's private line joined to the night's figures line
    # (funnel.with_month), for the report step to put in R2 as
    # views/funnel_line.txt. Prints neither line.
    fl = sub.add_parser("figures-line", help="join the month's private line to tonight's figures line")
    fl.add_argument("--month-line", required=True, help="the month_line.txt views-report wrote")
    fl.add_argument("--day-line", default=None, help="the funnel_line.txt the funnel step left tonight, if any")
    fl.add_argument("--day-file", default=None,
                    help="the funnel step's day.txt, the date of a line written without a day line "
                         "(default: yesterday, UTC)")
    fl.add_argument("--out", required=True, help="the joined line, written only when there is one")
    # The account funnel (funnel.py, docs/search-engines.md section 6): the
    # statement the count step sends to the accounts database, then the row
    # and line kept in the private views/ prefix. Neither prints a figure.
    fq = sub.add_parser("funnel-sql", help="print the account funnel's count statement for a finished UTC day")
    fq.add_argument("--day", default=None, help="YYYY-MM-DD (default: yesterday, UTC)")
    fn = sub.add_parser("funnel", help="keep the account funnel's row and line for a finished UTC day")
    fn.add_argument("--day", default=None, help="YYYY-MM-DD, the day the count step asked for (default: yesterday, UTC)")
    fn.add_argument("--accounts", default=None, help="Wrangler's JSON answer to funnel-sql's statement, when read")
    fn.add_argument("--summary", default=None, help="the roll-up's views/summary.csv, for the day's audience figures")
    fn.add_argument("--out", required=True, help="folder holding funnel.csv as downloaded; funnel_line.txt and "
                                                 "outcome.txt go beside it")
    # The old download files in R2 (prune_downloads): the listing through the
    # R2 REST API with the run's token (CLOUDFLARE_API_TOKEN and
    # CLOUDFLARE_ACCOUNT_ID from the environment, never an argument).
    pd = sub.add_parser("prune-downloads", help="find the yearly files under downloads/ that tonight's export no "
                                                "longer writes; report them (PRUNE_MODE report) or delete them")
    pd.add_argument("--csv", required=True, help="the export's CSV folder, whose files the upload step sent")
    pd.add_argument("--upload-outcome", default=None,
                    help="the outcome of the step that uploaded them; anything but success skips the prune")
    pd.add_argument("--save-db-outcome", default=None,
                    help="the outcome of the step that saved tonight's database to R2; a removal needs success")
    pd.add_argument("--out-dir", required=True, help=f"where {PRUNE_OUTCOME} and {PRUNE_SUMMARY} are written")
    pd.add_argument("--bucket", default=os.environ.get("BUCKET") or resilience.DATA_BUCKET,
                    help=f"the R2 bucket (default $BUCKET, else {resilience.DATA_BUCKET})")
    return parser


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    args = build_parser().parse_args(argv)
    handlers = {
        "pack": _pack, "prev-set": _prev_set, "split": _split, "join": _join, "restore": _restore, "verify": _verify,
        "status": _status, "gate": _gate, "live-version": _live_version, "live-commit": _live_commit, "smoke": _smoke,
        "checks": _checks,
        "attention": _attention, "notices": _notice_section, "site-bundle-check": _site_bundle_check,
        "indexnow": _indexnow, "rollup-views": _rollup_views, "import-search-console": _import_search_console,
        "views-report": _views_report, "org-review": _org_review, "funnel-sql": _funnel_sql, "funnel": _funnel,
        "figures-line": _figures_line, "prune-downloads": _prune_downloads,
    }
    return handlers[args.command](args)


def _org_review(args: argparse.Namespace) -> int:
    """Prints the object name alone on stdout (the workflow's upload reads it), and only when a review is due
    and its file exists; logs go to stderr. Always exits 0: the review never stops the run."""
    try:
        record = org_review(Path(args.db), Path(args.review), Path(args.out_dir), data_date=args.data_date)
    except Exception as exc:
        log.warning("org-review: %s", exc)
        return 0
    log.info("org-review: data date %s, %s", record["data_date"],
             "due" if record["due"] else "not due (the 1st and the 16th only)")
    if record["due"] and record["file"]:
        print(record["object"])
    return 0


def _pack(args: argparse.Namespace) -> int:
    ok, message, _ = pack(Path(args.db), Path(args.out), args.part_mib)
    (log.info if ok else log.error)("pack: %s", message)
    return 0 if ok else 1


def _prev_set(args: argparse.Namespace) -> int:
    try:
        names = prev_set(Path(args.dir), Path(args.out_dir), args.part_mib)
    except (OSError, ValueError) as exc:
        log.error("prev-set: %s", exc)
        return 1
    log.info("prev-set: %d part(s) and %s%s in %s", len(names), PREVIOUS, PARTS_SUFFIX, args.out_dir)
    return 0


def _split(args: argparse.Namespace) -> int:
    try:
        names = split_parts(Path(args.src), Path(args.out_dir), args.base, max(int(args.part_mib * 1024 * 1024), 1))
    except (OSError, ValueError) as exc:
        log.error("split: %s", exc)
        return 1
    log.info("split: %d part(s) and %s%s in %s", len(names), args.base, PARTS_SUFFIX, args.out_dir)
    return 0


def _join(args: argparse.Namespace) -> int:
    folder, out = Path(args.dir), Path(args.out)
    manifest = folder / (args.base + PARTS_SUFFIX)
    # A file already at --out must never pass for the joined one.
    out.unlink(missing_ok=True)
    if not manifest.is_file():
        log.error("join: %s is missing", manifest)
        return 1
    try:
        entries = read_manifest(manifest, args.base)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        log.error("join: %s", str(exc)[:200])
        return 1
    out.parent.mkdir(parents=True, exist_ok=True)
    why = join_parts(folder, entries, out)
    if why:
        log.error("join: %s", why)
        return 1
    log.info("join: %d part(s) of %s joined into %s (%s)", len(entries), args.base, out, _mib(out.stat().st_size))
    return 0


def _restore(args: argparse.Namespace) -> int:
    ok, record = restore_record(Path(args.dir), Path(args.db), _weekly_source(args.bucket))
    _write_json(Path(args.out), record)
    (log.info if ok else log.error)("restore: %s", record["message"])
    return 0 if ok else 1


def _verify(args: argparse.Namespace) -> int:
    try:
        record = json.loads(_read(args.restore) or "{}")
    except ValueError:
        record = {}
    counts = record.get("counts") if isinstance(record, dict) else None
    result = verify(Path(args.db), Path(args.static), _parse_time(_read(args.started_file)),
                    counts if isinstance(counts, dict) else {})
    _write_json(Path(args.out), result)
    for p in result["problems"]:
        log.warning("check: %s", p)
    _output(db_ok="true" if result["db_ok"] else "false", export_ok="true" if result["export_ok"] else "false")
    log.info("verify: db_ok=%s export_ok=%s", result["db_ok"], result["export_ok"])
    return 0


def _status(args: argparse.Namespace) -> int:
    verify_result = None
    try:
        verify_result = json.loads(_read(args.verify) or "null")
    except ValueError:
        verify_result = {"problems": ["the check results could not be read"]}
    steps = dict(item.split("=", 1) for item in args.step if "=" in item)
    status = run_status(Path(args.db), _read(args.started_file), verify_result, steps,
                        search=_read(args.search_outcome), records=_read(args.records_outcome),
                        views=_read(args.views_outcome),
                        restore_info=_read_json(args.restore), smoke=_read_json(args.smoke),
                        rollback=_read(args.rollback_outcome), version_before=_read(args.version_before),
                        checks=_read_json(args.checks), indexnow_outcome=_read(args.indexnow_outcome),
                        search_console=_read(args.search_console_outcome),
                        views_report=_read(args.views_report_outcome),
                        interest=read_interest(args.interest), interest_tried=args.interest is not None,
                        intraday_lookup=_read(args.intraday_lookup_outcome),
                        intraday_prune=_read(args.intraday_prune_outcome),
                        intraday_lookup_bytes=read_byte_count(args.intraday_lookup_bytes),
                        link_sample=_read(args.link_sample_outcome),
                        link_sample_broken=read_broken_links(args.link_sample_broken),
                        link_sample_hosts=read_link_hosts(args.link_sample_broken),
                        org_review=_read(args.org_review_outcome), org_review_record=_read_json(args.org_review_summary),
                        funnel=_read(args.funnel_outcome), accounts_backup=_read(args.accounts_backup_outcome),
                        tests=_read_json(args.tests), search_detail=_read(args.search_detail_outcome),
                        index_sample=_read(args.index_sample_outcome),
                        downloads_prune=_read(args.downloads_prune_outcome),
                        downloads_prune_record=_read_json(args.downloads_prune_summary))
    _write_json(Path(args.out), status)
    print(json.dumps(status, indent=1))
    return 0


GATE_NOW_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:Z|[+-]\d{2}:\d{2})")


def _gate(args: argparse.Namespace) -> int:
    # Any fault here runs the refresh: a needless run costs minutes, a
    # wrongly skipped one costs the day.
    try:
        # A whole instant with its zone, as date -u writes it; a date alone
        # would read as midnight and skip the day.
        now = resilience._parse_iso(args.now) if GATE_NOW_RE.fullmatch(args.now or "") else None
        if now is None:
            raise ValueError("--now is not an ISO time with its zone")
        skip, reason = resilience.gate(_read_json(args.status), now)
    except Exception as exc:
        skip, reason = False, f"the gate could not decide ({type(exc).__name__}), so the refresh runs"
    log.info("gate: %s", reason)
    _output(skip="true" if skip else "false")
    return 0


def _live_version(args: argparse.Namespace) -> int:
    version = resilience.live_version(_read(args.file) or "")
    if version is None:
        log.warning("live-version: no version id in %s, so a broken deploy cannot be rolled back tonight", args.file)
        return 1
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(version + "\n", encoding="utf-8")
    _output(version_id=version)
    log.info("live-version: %s", version)
    return 0


def _live_commit(args: argparse.Namespace) -> int:
    """Prints the commit alone on stdout (the workflow reads it); logs go to stderr."""
    try:
        commit = resilience.live_commit(_read(args.file) or "")
    except (OSError, UnicodeDecodeError):
        commit = None
    if commit is None:
        log.warning("live-commit: the version in %s names no commit it was deployed from", args.file)
        return 1
    log.info("live-commit: %s", commit)
    print(commit)
    return 0


def _smoke(args: argparse.Namespace) -> int:
    stats = _read_json(args.stats)
    data_date = args.data_date or (stats.get("data_as_of") if isinstance(stats, dict) else None)
    data_date = data_date if isinstance(data_date, str) and data_date.strip() else None
    http = _session()
    try:
        result = resilience.smoke(http, args.base_url, data_date, resilience.smoke_paths(stats), settle=args.settle,
                                  key=resilience.check_key())
    finally:
        http.close()
    _write_json(Path(args.out), result)
    _output(verdict=result["verdict"])
    raw = os.environ.get(resilience.CHECK_KEY_ENV, "").strip()
    sent = "sent" if result["keyed"] else "not sent (not well formed)" if raw and resilience.check_key() is None \
        else "not sent (not the site's own https host)" if raw else "not set"
    (log.error if result["verdict"] == "broken" else log.info)("smoke: %s: %s (check key %s)", result["verdict"], result["detail"],
                                                              sent)
    return 1 if result["verdict"] == "broken" else 0


def _checks(args: argparse.Namespace) -> int:
    today = date.fromisoformat(args.today)
    http = _session() if resilience.checks_due(today) else None
    try:
        result = resilience.run_checks(today, os.environ, http, domain=args.domain)
    finally:
        if http is not None:
            http.close()
    _write_json(Path(args.out), result)
    if not result["due"]:
        log.info("checks: not due (they run on the first day of a month)")
        return 0
    for name in ("deploy_token", "analytics_token", "domain"):
        entry = result.get(name) or {}
        log.info("checks: %s: %s%s", name, entry.get("state"), f" ({entry['detail']})" if entry.get("detail") else "")
    for item in result["items"]:
        log.warning("checks: %s", item)
    return 0


def _attention(args: argparse.Namespace) -> int:
    status = _read_json(args.status)
    items = resilience.attention_items(status)
    run_at = status.get("run_at") if isinstance(status, dict) else None
    day = run_at[:10] if isinstance(run_at, str) and len(run_at) >= 10 else datetime.now(timezone.utc).date().isoformat()
    texts = resilience.issue_texts(items, args.run_url, day)
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "items.txt").write_text("".join(f"{i}\n" for i in items), encoding="utf-8")
    for name, file in (("title", "title.txt"), ("body", "body.md"), ("comment", "comment.md"), ("close", "close.md")):
        (out / file).write_text(texts[name], encoding="utf-8")
    for item in items:
        print("ATTENTION:", item)
    # Notices are information: shown in the step's log, never counted, so
    # they neither fail the step nor open the issue.
    for notice in resilience.notice_items(status):
        print("NOTICE:", notice)
    return 1 if items else 0


def _notice_section(args: argparse.Namespace) -> int:
    """The run's notices for LAST_RUN.md, one per line; nothing when there are none. The sources in NOT_IN_LAST_RUN
    are left out: the record carries their outcome word on a line of its own."""
    status = _read_json(args.status)
    if isinstance(status, dict) and isinstance(status.get("notices"), list):
        status = {**status, "notices": [n for n in status["notices"]
                                        if not (isinstance(n, dict) and n.get("source") in NOT_IN_LAST_RUN)]}
    notices = resilience.notice_items(status)
    if notices:
        print("Notices from this run (information; nothing failed):")
        print()
        for notice in notices:
            print(f"- {' '.join(notice.split())}")
    return 0


def _indexnow(args: argparse.Namespace) -> int:
    # Exit 1 only for a rejection: the key file or the payload is wrong and
    # stays wrong until someone fixes it, so the step shows red. A rate limit
    # or an outage clears by itself; the run status records it either way.
    out = Path(args.out_dir) if args.out_dir else config.OUT_DIR / "indexnow"
    record = indexnow.run(Path(args.db), args.since, args.site_url, out, http_factory=_session, dry_run=args.dry_run)
    rejected = record["outcome"].startswith("rejected")
    detail = f" ({record['detail']})" if record.get("detail") else ""
    (log.error if rejected else log.info)("indexnow: %s%s", record["outcome"], detail)
    log.info("indexnow: %d URLs selected, %d accepted, %d of %d batches sent; the list is in %s",
             record["urls"], record["accepted"], record["sent"], record["batches"], out / indexnow.URLS_FILE)
    return 1 if rejected else 0


def _rollup_views(args: argparse.Namespace) -> int:
    """Exit 1 only when the roll-up failed. The workflow writes the outcome
    for the run status itself, after the uploads, because a night counts as
    rolled up only once its files are in R2."""
    from . import views_rollup

    day = date.fromisoformat(args.day) if args.day else None
    outcome = views_rollup.run(Path(args.out) if args.out else None, day=day,
                               stats_path=Path(args.stats) if args.stats else None)
    log.info("rollup-views: %s", outcome)
    print(f"rollup-views: {outcome}")
    return 1 if outcome == "failed" else 0


def _import_search_console(args: argparse.Namespace) -> int:
    """Exit 1 only when the daily totals' import failed. outcome.txt holds that
    outcome for the workflow, which reports it once the file is in R2;
    detail_outcome.txt and index_outcome.txt hold the outcomes of the figures
    by page and query and of the index sample, which run whatever the totals
    did and fail soft."""
    from . import index_sample, search_console, search_detail

    folder = Path(args.out) if args.out else config.OUT_DIR / "search_console"
    outcome = search_console.run(folder)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "outcome.txt").write_bytes(f"{outcome}\n".encode("utf-8"))
    detail = search_detail.run(folder)
    (folder / search_detail.OUTCOME).write_bytes(f"{detail}\n".encode("utf-8"))
    sample = index_sample.run(folder, static=Path(args.static) if args.static else None,
                              db=Path(args.db) if args.db else None)
    (folder / index_sample.OUTCOME).write_bytes(f"{sample}\n".encode("utf-8"))
    log.info("import-search-console: %s; by page and query: %s; index sample: %s", outcome, detail, sample)
    print(f"import-search-console: {outcome}; by page and query: {detail}; index sample: {sample}")
    return 1 if outcome == "failed" else 0


def _views_report(args: argparse.Namespace) -> int:
    """Exit 1 only when the report failed; "waiting" and "no data" are not failures."""
    from . import views_report

    today = date.fromisoformat(args.today) if args.today else datetime.now(timezone.utc).date()
    month = args.month or views_report.report_month(today)
    out = Path(args.out)
    def given(value: str | None) -> Path | None:
        return Path(value) if value else None

    outcome = views_report.run(out, month, today, Path(args.summary), given(args.search),
                               interest=read_interest(args.interest), funnel_path=given(args.funnel),
                               pages_path=given(args.search_pages), queries_path=given(args.search_queries),
                               index_path=given(args.index_sample))
    out.mkdir(parents=True, exist_ok=True)
    (out / "outcome.txt").write_text(outcome + "\n", encoding="utf-8")
    log.info("views-report %s: %s", month, outcome)
    print(f"views-report {month}: {outcome}")
    return 1 if outcome == "failed" else 0


def _funnel_day(value: str | None) -> date:
    from . import funnel

    return date.fromisoformat(value) if value else funnel.previous_day()


def _funnel_sql(args: argparse.Namespace) -> int:
    """Prints the statement alone on stdout, for the workflow's --command."""
    from . import funnel

    print(funnel.accounts_sql(_funnel_day(args.day)))
    return 0


def _funnel(args: argparse.Namespace) -> int:
    """Exit 1 only when the record could not be written. The workflow writes the
    outcome for the run status itself, once both files are in R2. Prints the
    outcome word and nothing else: the run log is public."""
    from . import funnel

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    outcome = funnel.run(out, _funnel_day(args.day), Path(args.accounts) if args.accounts else None,
                         Path(args.summary) if args.summary else None)
    (out / funnel.OUTCOME).write_text(outcome + "\n", encoding="utf-8")
    print(f"funnel: {outcome}")
    return 1 if outcome == "failed" else 0


def _figures_line(args: argparse.Namespace) -> int:
    """Exit 1, with nothing at --out, when there is no line to put in R2 (no month line, or none that fits).
    Prints a word about what was joined and never either line: the run log is public."""
    from . import funnel

    def text(path: str | None) -> str | None:
        try:
            return _read(path)
        except (OSError, UnicodeDecodeError):
            return None

    out = Path(args.out)
    # A line left by an earlier call must never go up in place of tonight's.
    out.unlink(missing_ok=True)
    month = text(args.month_line)
    if not month:
        print("figures-line: no month line, nothing to join")
        return 1
    try:
        day = date.fromisoformat(text(args.day_file) or "")
    except ValueError:
        day = funnel.previous_day()
    day_line = text(args.day_line)
    joined = funnel.with_month(day_line, month, day)
    if joined is None:
        print("figures-line: the month's line does not fit, nothing to join")
        return 1
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(joined + "\n", encoding="utf-8", newline="\n")
    had_day = day_line is not None and funnel.is_figures_line(day_line)
    print("figures-line: the month joined to " + ("tonight's line" if had_day else "a line without the day's figures"))
    return 0


def _bucket(bucket: str) -> resilience.R2Rest | None:
    """The bucket through the run's token, when CLOUDFLARE_API_TOKEN and CLOUDFLARE_ACCOUNT_ID are in the
    environment (always in the workflow); None otherwise."""
    token = (os.environ.get("CLOUDFLARE_API_TOKEN") or "").strip()
    account = (os.environ.get("CLOUDFLARE_ACCOUNT_ID") or "").strip()
    if not token or not account:
        return None
    try:
        return resilience.R2Rest(_session(), account, token, bucket)
    except Exception as exc:
        log.warning("prune-downloads: the bucket cannot be read (%s)", type(exc).__name__)
        return None


def _prune_downloads(args: argparse.Namespace) -> int:
    """Writes the outcome word to last_outcome.txt and the record to summary.json in --out-dir; logs the outcome
    and the notice, never a token. Exit 1 when the outcome is "failed" or "refused" (the step shows red; it is
    allowed to fail), else 0. Nothing reaches the bucket unless the upload saved every file."""
    r2 = _bucket(args.bucket) if args.upload_outcome == "success" else None
    try:
        record = prune_downloads(r2, Path(args.csv), args.upload_outcome, save_db=args.save_db_outcome)
    finally:
        try:
            if r2 is not None:
                r2.http.close()
        except Exception:
            pass
    out = Path(args.out_dir)
    try:
        out.mkdir(parents=True, exist_ok=True)
        (out / PRUNE_SUMMARY).write_bytes(json.dumps(record, indent=1).encode("utf-8"))
        (out / PRUNE_OUTCOME).write_bytes(f"{record['outcome']}\n".encode("utf-8"))
    except OSError as exc:
        log.error("prune-downloads: the outcome could not be written (%s)", type(exc).__name__)
        return 1
    log.info("prune-downloads: %s (mode %s)", record["outcome"], record["mode"])
    if record["notice"]:
        log.info("prune-downloads: %s", record["notice"])
    return 1 if record["outcome"] in ("failed", "refused", resilience.PRUNE_ALARM) else 0


def _summary(lines: list[str]) -> None:
    """Lines for the run's summary page, when run inside a workflow."""
    target = os.environ.get("GITHUB_STEP_SUMMARY")
    if not target:
        return
    with open(target, "a", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n\n")


def _cell(text: Any) -> str:
    return str(text).replace("|", "\\|")


def _site_bundle_check(args: argparse.Namespace) -> int:
    http = _session()
    try:
        record, live_stats = resilience.bundle_check(
            http, args.base_url, Path(args.bundle), Path(args.saved_stats) if args.saved_stats else None,
            retry_after=args.retry_after)
    finally:
        http.close()
    files = record["files"]
    for f in files:
        (log.info if f["result"] == "same" else log.error)("site-bundle-check: %s", f["note"])
    rows = [f"#### {_cell(args.title)}", "", "| File | Compared with | Result |", "|---|---|---|"]
    rows += [f"| {_cell(f['file'])} | {_cell(f['against'])} | {_cell(f['result'])} |" for f in files]
    failed = [f for f in files if f["result"] != "same"]
    if failed:
        rows += ["", f"{len(failed)} of {len(files)} comparisons failed: " + "; ".join(_cell(f["note"]) for f in failed)]
        log.error("site-bundle-check: %d of %d comparisons failed", len(failed), len(files))
    else:
        log.info("site-bundle-check: %d comparisons, every file the same", len(files))
    _summary(rows)
    if record["ok"] and args.keep_live_stats and live_stats is not None:
        Path(args.keep_live_stats).parent.mkdir(parents=True, exist_ok=True)
        Path(args.keep_live_stats).write_bytes(live_stats)
    return 0 if record["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
