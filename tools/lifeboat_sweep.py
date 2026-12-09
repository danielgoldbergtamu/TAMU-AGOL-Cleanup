"""Checks every ArcGIS Online item against its Lifeboat copy, year by year, without stopping (the Lifeboat sweep).

Why: an item can be a removal candidate only when its Lifeboat copy is shown complete: the item, its owner, its
sharing, groups and their members, and what it uses and what uses it (docs/removal-criteria.md). The maintainer
decided (7 December 2026) that this runs on the cluster, continuously, until every item has been checked, and then
keeps going on the items that change (docs/backup-check-plan.md, "Checking every year").

Each pass first goes through the accounts, a batch at a time, every item of theirs created in the restored years, each
batch handed over as it finishes. With --owner-order, every account in the organization (Dan, 9 December 2026: "Our
sweeps for data and users should be running against all users in the site", 1A), in three groups: first the accounts
the site classifies as not current (no current affiliation, or not in Entra) that own content, in the order they will be
removed (Dan, 7 December 2026: "start with the oldest users first since that is the order we will be deleting from");
then the current accounts that own content; then every account that owns none (only the account and its groups are
checked). Within each group the longest since its last sign-in first (never signed in before all). Then the years: the reviewed restored years first, oldest first, then every other year from
--first-year to this year (their results are recorded, but those items are never offered for deletion). For each
year it runs tools/lifeboat_check.py, which checks only the items never checked, changed since their last check, or
checked by an older CHECK_VERSION, and saves every result as it goes (a stopped sweep loses nothing). Each year's
run is handed over at once: tools/lifeboat_export.py --run-id writes its rows into the inbox (--inbox), where the
next daily or dashboards-only run adds them to the database and the site shows them.

When a whole pass checks nothing new, it waits --idle-hours before the next. A failed year is logged and retried
in the next pass, after a pause.

Reads only, from ArcGIS Online and the Lifeboat (both accounts checked read-only before each year's run). Writes
only its own database (--db) and the inbox. Deletes nothing anywhere, except its own handed-over files in the inbox once
the daily run has taken them in (recorded in Postgres, public._meta), or older than --keep-days.

    python tools/lifeboat_sweep.py --db /work/lifeboat-check.duckdb --inbox /handover \
        --restored-years /config/lifeboat_restored_years.csv
    python tools/lifeboat_sweep.py ... --owner-order   owners in removal order first (from Postgres)
    python tools/lifeboat_sweep.py ... --once        one pass, then stop (tests)
"""
import argparse
import datetime
import glob
import os
import sys
import time
import traceback

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lifeboat_check  # noqa: E402
import lifeboat_export  # noqa: E402
import agol_pg  # noqa: E402  (importable once lifeboat_check has put the repository on the path)
import agol_pg_sync  # noqa: E402


def log(msg):
    print(f"[{datetime.datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


def wait_for(seconds, why):
    """Sleep, telling the site (the heartbeat) until when, so a planned wait is not shown as a stall."""
    until = datetime.datetime.now().astimezone() + datetime.timedelta(seconds=seconds)
    lifeboat_check.beat(force=True, state="waiting", why=why, until=until.isoformat(timespec="seconds"))
    time.sleep(seconds)


def year_order(restored_csv, first_year, last_year=None):
    """Restored years first (oldest first), then the others up to this year."""
    last_year = last_year or datetime.date.today().year
    restored = sorted(y for y in {y for y, _, _ in lifeboat_export.restored_years(restored_csv)} if first_year <= y <= last_year)
    others = [y for y in range(first_year, last_year + 1) if y not in restored]
    return restored + others


OWNER_BATCH = 25   # accounts per check run: one search, and results handed over every batch


def owner_order():
    """Every account, in the order to check them, from Postgres (the PG* variables; phase 6 of kubernetes-config#289,
    D-0184): not current with content (the removal order), then current with content, then those with none; within
    each, the longest since their last sign-in first, never signed in before all. Returns (accounts, counts by group)."""
    import psycopg
    with psycopg.connect("", connect_timeout=10, application_name="agol sweep owner order",
                         options="-c default_transaction_read_only=on") as c:
        rows = c.execute("""SELECT "user", CASE WHEN COALESCE(items, 0) = 0 THEN 2 WHEN classification = 'current' THEN 1 ELSE 0 END AS grp
            FROM public.dash_account
            ORDER BY grp, (CASE WHEN last_login ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}' THEN CAST(left(last_login, 10) AS date) END)
                     ASC NULLS FIRST, lower("user")""").fetchall()
    counts = [sum(1 for _, g in rows if g == k) for k in (0, 1, 2)]
    return [u for u, _ in rows], counts


def unhanded_runs(db_path):
    """Check runs with rows not handed over yet: this one, and any run stopped part way (a restart, 7 December 2026:
    its finished checks are reused by later runs as unchanged, so they would otherwise never reach the site)."""
    import duckdb
    with duckdb.connect(db_path) as c:
        c.execute("CREATE TABLE IF NOT EXISTS SWEEP_HandedOver (run_id VARCHAR, handed_at TIMESTAMP, file VARCHAR)")
        if not c.execute("SELECT 1 FROM information_schema.tables WHERE table_name = 'LIFEBOAT_Check'").fetchone():
            return []
        return [r for (r,) in c.execute("SELECT DISTINCT run_id FROM LIFEBOAT_Check WHERE run_id NOT IN (SELECT run_id FROM SWEEP_HandedOver) "
                                        "ORDER BY run_id").fetchall()]


def hand_over(args, label):
    """Every run not handed over yet, into one file in the inbox, and recorded as handed over."""
    import duckdb
    runs = unhanded_runs(args.db)
    if not runs:
        return
    removed = prune(args.inbox, args.keep_days)
    if removed:
        log(f"inbox: {removed} file(s) removed (taken in by the daily run, or older than {args.keep_days} days)")
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    out = os.path.join(args.inbox, f"lifeboat-sweep_{stamp}_{label}.duckdb")
    lifeboat_export.main(["--db", args.db, "--restored-years", args.restored_years, "--run-id", ",".join(runs), "--out", out])
    with duckdb.connect(args.db) as c:
        c.executemany("INSERT INTO SWEEP_HandedOver VALUES (?, ?, ?)", [(r, datetime.datetime.now(), os.path.basename(out)) for r in runs])
    log(f"handed over {len(runs)} run(s): {', '.join(runs)}")


def run_and_hand_over(args, label, check_args):
    """One check run, then its results, and those of any run stopped part way, handed over. Returns (checked, items)."""
    lifeboat_check.beat(force=True, state="reading", batch=label)   # listing the Lifeboat and ArcGIS Online before checking
    run_id, checked, items = lifeboat_check.main(check_args + ["--db", args.db])
    log(f"{label}: {items} items, {checked} checked this time (run {run_id})")
    try:
        hand_over(args, label)
    finally:   # a failed hand-over (a full inbox, 9 December 2026) must not stop the copy to Postgres as well
        to_postgres(args)
    return checked, items


# the sweep's own working list, never copied: the Lifeboat's item list, one row per item per run (4.8 million rows on
# 8 December 2026, 73 s to copy after every batch of under 2 minutes); nothing outside the sweep reads it, and the
# hand-over does not carry it
SWEEP_ONLY = ("LIFEBOAT_Items",)
# at most every 5 minutes, and at the end of each pass (8 December 2026: owner batches with nothing to check take 10
# to 15 s, and a copy after each took about 3.5 s of them)
COPY_SECONDS = 300
_copied_at = [0.0]


def to_postgres(args, now=False):
    """The sweep's own tables, copied into Postgres schema sweep after each batch (kubernetes-config#289 phase 3,
    D-0180), apart from the job database's (which has its own LIFEBOAT_* tables, from the hand-over). The hand-over
    stays until the two have been compared (tools/pg_compare_sweep.py). Never stops the sweep. At most every
    COPY_SECONDS; now: whatever the time since the last copy (the end of a pass)."""
    import duckdb
    if not agol_pg.configured() or (not now and time.time() - _copied_at[0] < COPY_SECONDS):
        return
    _copied_at[0] = time.time()
    with duckdb.connect(args.db) as c:
        r = agol_pg_sync.sync(c, source="sweep", schema="sweep", quiet=True, exclude=SWEEP_ONLY)
    log(f"postgres: {len(r['copied'])} table(s) copied, {r['same']} unchanged, {r['seconds']} s"
        + (f"; FAILED: {'; '.join(r['failed'])}" if r["failed"] else ""))


def taken_in():
    """The inbox files the daily run has taken in, by name: its record, copied to Postgres (public._meta). Empty when
    Postgres is not configured or cannot be read (then only --keep-days prunes)."""
    if not agol_pg.configured():
        return set()
    try:
        import psycopg
        with psycopg.connect("", connect_timeout=10, application_name="agol sweep prune",
                             options="-c default_transaction_read_only=on") as c:
            rows = c.execute("SELECT value FROM public._meta WHERE key LIKE %s", ["lifeboat_ingested:%"]).fetchall()
    except Exception as e:
        log(f"prune: could not read what the daily run has taken in ({e.__class__.__name__}); by age only")
        return set()
    return {os.path.basename(v.split(" at ")[0]) for (v,) in rows if v}


# 9 December 2026: the inbox is a 1 GiB disk, and with 25-owner batches the sweep hands over about 190 files a day
# (2.7 MB each, 0.5 GB a day), so 14 days of files filled it in under two days and the hand-over failed with
# "No space left on device". A file the daily run has taken in is not needed again; one it has not is kept for
# keep_days. Pruned before every hand-over, not only at the end of a pass (which a stall restart never reaches).
def prune(inbox, keep_days, taken=None):
    """The sweep's own handed-over files the daily run has taken in, or older than keep_days, and any part-written
    file over an hour old (a hand-over that failed part way). Returns the number removed."""
    taken = taken_in() if taken is None else taken
    now = time.time()
    removed = 0
    for f in glob.glob(os.path.join(inbox, "lifeboat-sweep_*.duckdb")):
        if os.path.basename(f) in taken or os.path.getmtime(f) < now - keep_days * 86400:
            os.remove(f)
            removed += 1
    for f in glob.glob(os.path.join(inbox, "lifeboat-sweep_*.duckdb.part")):
        if os.path.getmtime(f) < now - 3600:
            os.remove(f)
            removed += 1
    return removed


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--db", required=True, help="the sweep's own check database")
    ap.add_argument("--inbox", required=True, help="where each run's results are handed over")
    ap.add_argument("--restored-years", required=True, help="the reviewed lifeboat_restored_years.csv")
    ap.add_argument("--first-year", type=int, default=2010, help="the oldest creation year to check (default 2010)")
    ap.add_argument("--last-year", type=int, help="the newest creation year to check (default this year; tests)")
    ap.add_argument("--idle-hours", type=float, default=6, help="wait after a pass that checked nothing new")
    ap.add_argument("--retry-minutes", type=float, default=15, help="wait after a year that failed")
    ap.add_argument("--keep-days", type=int, default=14, help="handed-over files kept in the inbox")
    ap.add_argument("--once", action="store_true", help="one pass, then stop")
    ap.add_argument("--owner-order", action="store_true", help="check every account first, the not current ones first, longest since "
                                                                "their last sign-in first (read from Postgres)")
    args = ap.parse_args(argv)
    os.makedirs(args.inbox, exist_ok=True)
    os.makedirs(os.path.dirname(os.path.abspath(args.db)), exist_ok=True)
    try:   # what a run stopped part way (a restart) had finished, before anything else
        hand_over(args, "resumed")
    except Exception as e:
        log(f"hand-over of earlier runs failed: {e}")
    passes = 0
    while True:
        passes += 1
        years = year_order(args.restored_years, args.first_year, args.last_year)   # read again each pass: the list grows
        log(f"pass {passes}: years {years}")
        checked_pass, failed = 0, []
        restored = sorted({y for y, _, _ in lifeboat_export.restored_years(args.restored_years)})
        if args.owner_order and restored:
            try:
                owners, counts = owner_order()
            except Exception:
                owners, counts = [], [0, 0, 0]
                log(f"owner order: could not be read, years only this pass:\n{traceback.format_exc()}")
            log(f"owner order: {len(owners)} accounts ({counts[0]} not current with content, {counts[1]} current with content, "
                f"{counts[2]} with none), {restored[0]} to {restored[-1]}")
            for b in range(0, len(owners), OWNER_BATCH):
                batch = owners[b:b + OWNER_BATCH]
                try:
                    checked, _ = run_and_hand_over(args, f"owners-{b + 1}-{b + len(batch)}",
                                                   ["--from-year", str(restored[0]), "--to-year", str(restored[-1]), "--owners", ",".join(batch),
                                                    "--batch", f"owners-{b + 1}-{b + len(batch)}", "--queue-size", str(len(owners))])
                    checked_pass += checked
                except SystemExit as e:
                    log(f"owners {b + 1}-{b + len(batch)}: REFUSED: {e}")
                    raise
                except Exception:
                    failed.append(f"owners {b + 1}-{b + len(batch)}")
                    log(f"owners {b + 1}-{b + len(batch)}: failed, retried next pass:\n{traceback.format_exc()}")
                    wait_for(args.retry_minutes * 60, "a batch failed: waiting to go on")
        for y in years:
            try:
                checked, _ = run_and_hand_over(args, str(y), ["--from-year", str(y), "--to-year", str(y), "--batch", str(y)])
                checked_pass += checked
            except SystemExit as e:   # a refusal (not read-only, settings missing): stop, and say why
                log(f"{y}: REFUSED: {e}")
                raise
            except Exception:
                failed.append(y)
                log(f"{y}: failed, retried next pass:\n{traceback.format_exc()}")
                wait_for(args.retry_minutes * 60, "a year failed: waiting to go on")
        prune(args.inbox, args.keep_days)
        to_postgres(args, now=True)
        log(f"pass {passes} done: {checked_pass} items checked" + (f"; failed years {failed}" if failed else ""))
        if args.once:
            return
        if checked_pass == 0 and not failed:
            log(f"nothing new: waiting {args.idle_hours} h")
            wait_for(args.idle_hours * 3600, "nothing new: waiting")


if __name__ == "__main__":
    main()
