"""The daily job: refresh everything from ArcGIS Online and rebuild the dashboards. Read-only in ArcGIS Online.

Steps, each its own process (DuckDB has one writer at a time; each step opens the database, writes, and closes):

  0. read-only check   stops the run unless the service account can only view (tools/check_read_only.py); each
                       later step that signs in checks again
  1. group inventory   which items are shared to which groups (tools/group_inventory.py): weekly, not daily
                       (D-0207, kubernetes-config#360): it takes about 13 minutes, so a run reuses the newest inventory
                       while it is less than AGOL_GROUPS_EVERY_DAYS (default 7) days old. By age, not by weekday, so a
                       missed day never skips a week. --groups or AGOL_GROUPS_FORCE=1 takes a new one now.
  2. Entra lookup      the newest lookup file left in the inbox (AGOL_ENTRA_INBOX, default data/entra-inbox), its
                       history recorded once; if there is none, the lookup already in the database is used again.
                       (Until TAMU IT grants an app registration, the lookup needs a person's Microsoft sign-in, so
                       it is run on a workstation: python TAMU_AGOL_EntraID.py ... --no-history, and the .csv and
                       .people.csv it writes are copied to the inbox.)
  3. catalog           the newest AGOL reports, the directory (MQS) lookup, history (TAMU_AGOL_Catalog.py)
  3b. dependencies     what every item depends on, org-wide, for the delete gate (tools/item_dependencies.py): only new
                       and changed items, at most AGOL_DEPS_MINUTES (default 90) a run; the first full build (about 10
                       hours) spreads over about a week, maps and apps first (kubernetes-config#279)
  3c. credits          the credit balance, each account's use per day and service, and the credit reports
                       (tools/credits.py, kubernetes-config#312); at most AGOL_CREDITS_MINUTES (default 20) filling
                       earlier days; a failure is logged and the run goes on
  4. delete status     a DRY RUN only: projected statuses, nothing saved (TAMU_AGOL_DeleteStatus.py --dry-run)
  5. removal summary   counts and review lists (tools/removal_summary.py)
  6. snapshot          one row per member for this report date (dashboard/build_dashboard_data.py); a rerun on the
                       same date adds another, and the newest is the one shown
  7. dashboards        both editions' data, into the database (DASH_* tables) (dashboard/build_full_dashboard.py)
  8. hand-over         the Lifeboat check's results left in the Lifeboat inbox (AGOL_LIFEBOAT_INBOX, default
                       data/lifeboat-inbox; tools/lifeboat_export.py on the workstation), for the review page

After every step, and at the end of the run, the tables that changed are copied to PostgreSQL, which the site reads
(agol_pg_sync, tools/pg_site_tables.py). After a step only the site tables built from what it copied are built again;
at the end of a run that changed anything, all of them once (kubernetes-config#360, D-0207). Until phase 6 of
kubernetes-config#289 (D-0184) the site read a DuckDB copy published as a step 8 (agol-serve.duckdb); that copy is no
longer made.

Nothing here changes or removes anything in ArcGIS Online, and it never saves a delete status: removals stay a
separate, manual step after the maintainer's written approval (CLAUDE.md, "Deleting").

Usage:
    python pipeline_daily.py [--skip-groups | --groups] [--members-csv F --items-csv F] [--mqs-csv F]   (files: for tests)
    python pipeline_daily.py --dashboards-only    only steps 7 and 8, from what the database already holds (and
                                                  the Lifeboat inbox), then copied to Postgres
    python pipeline_daily.py --dependencies-only [--minutes N]   only the item dependencies (step 3b), copied to
                                                  Postgres as it goes, at any time, until done (stops before 06:30) (kubernetes-config 18-item-dependencies.ps1)
    python pipeline_daily.py --handover-only      only the hand-over (step 8): the Lifeboat inbox and the deletion
                                                  ledger taken in, then copied to Postgres (seconds, not minutes;
                                                  kubernetes-config#259). The site reads those tables live, so the
                                                  dashboards (step 7) need not be built again for them.
"""
import argparse
import datetime
import glob
import hashlib
import json
import os
import subprocess
import sys

from dotenv import load_dotenv

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(SCRIPT_DIR, ".env"), override=True)

import agol_db as db  # noqa: E402
import agol_pg  # noqa: E402
import agol_pg_sync  # noqa: E402
from TAMU_AGOL_Runs import Run  # noqa: E402


_SITE = {"changed": False}   # whether any copy of this process changed a table (the full site build at the end)


def to_postgres(after, full=False):
    """The tables that changed, copied into Postgres (kubernetes-config#289 phase 3, D-0180): after each step and once
    more at the end. Never stops the run: DuckDB stays the record until phase 6. Nothing where Postgres is not set.
    After a step, only the site tables built from what it copied are built again (kubernetes-config#360, D-0207: all
    of them after every step took about 11 minutes a run); full=True (the end of a run) builds all of them once if
    anything changed during the run."""
    if not agol_pg.configured():
        return
    try:
        con = db.connect()
    except Exception as e:   # another process has the database (a run going): the next copy takes it
        print(f"  postgres: not copied after {after} ({str(e)[:160]})", flush=True)
        return
    try:
        r = agol_pg_sync.sync(con, quiet=True)
        print(f"  postgres, after {after}: {len(r['copied'])} table(s) copied, {r['same']} unchanged, {r['seconds']} s"
              + (f"; FAILED: {'; '.join(r['failed'])}" if r["failed"] else ""), flush=True)
        changed = r["copied"] + r["dropped"]
        _SITE["changed"] = _SITE["changed"] or bool(changed)
        if changed or (full and _SITE["changed"]):   # the site's own tables, worked out again (phase 4)
            current = db.current_groups(con)
            con.close()
            con = None
            site_tables(current, None if full else changed)
    finally:
        if con is not None:
            con.close()


def site_tables(current_groups, changed=None):
    """The tables the site works out from the job's (tools/pg_site_tables.py, #289 phase 4), built again in Postgres:
    only those built from changed (the job's tables just copied), or all of them when None. Never stops the run."""
    try:
        sys.path.insert(0, os.path.join(SCRIPT_DIR, "tools"))
        import pg_site_tables
        with agol_pg.connect("agol site tables") as c:
            pg_site_tables.build(c, current_groups, changed=changed)
    except Exception as e:
        print(f"  postgres site tables: not built ({str(e)[:300]})", flush=True)


def step(name, args, run, show=False):
    """Runs one step as its own process, its output in <run>/<name>.log; stops the job if it fails. show: also print
    its output as it comes, so the job's log (and 18-item-dependencies.ps1 following it) shows the progress (Dan,
    8 December 2026: "report results to the screen/prompt in addition to writing them to the output file")."""
    log_path = run.path(f"{name}.log")
    step_started = datetime.datetime.now()
    print(f"[{datetime.datetime.now():%H:%M:%S}] {name}: {' '.join(os.path.basename(a) if i == 0 else a for i, a in enumerate(args))}", flush=True)
    with open(log_path, "w", encoding="utf-8") as log:
        if show:
            proc = subprocess.Popen([sys.executable, "-u", *args], cwd=SCRIPT_DIR, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    text=True, encoding="utf-8", errors="replace")
            for line in proc.stdout:
                log.write(line)
                log.flush()
                print(f"  {line}", end="", flush=True)
            result = subprocess.CompletedProcess(args, proc.wait())
        else:
            result = subprocess.run([sys.executable, "-u", *args], cwd=SCRIPT_DIR, stdout=log, stderr=subprocess.STDOUT)
    if hasattr(run, "step_time"):
        run.step_time(name, step_started, datetime.datetime.now(), result.returncode)
    to_postgres(name)
    if result.returncode != 0:
        tail = open(log_path, encoding="utf-8", errors="replace").read()[-1500:]
        raise RuntimeError(f"step '{name}' failed (exit {result.returncode}); see {log_path}\n{tail}")


def entra_lookup(run):
    """The Entra lookup file for this run: the newest one in the inbox (its history recorded the first time it is
    seen), else the lookup already loaded, written out again."""
    inbox = os.environ.get("AGOL_ENTRA_INBOX") or os.path.join(SCRIPT_DIR, "data", "entra-inbox")
    found = sorted((p for p in glob.glob(os.path.join(inbox, "*.csv")) if not p.endswith(".people.csv")), key=os.path.getmtime)
    if found:
        path = found[-1]
        digest = hashlib.sha256(open(path, "rb").read()).hexdigest()[:16]
        with db.connect() as con:
            con.execute("CREATE TABLE IF NOT EXISTS _meta (key VARCHAR PRIMARY KEY, value VARCHAR)")
            seen = con.execute("SELECT value FROM _meta WHERE key = ?", [f"entra_ingested:{digest}"]).fetchone()
        if not seen:
            from TAMU_AGOL_EntraID import record_history_from_files
            record_history_from_files(path)
            with db.connect() as con:
                con.execute("INSERT OR REPLACE INTO _meta VALUES (?, ?)", [f"entra_ingested:{digest}", f"{path} at {datetime.datetime.now():%Y-%m-%d %H:%M}"])
            print(f"recorded the history of {os.path.basename(path)}")
        run.note(entra_lookup=path, entra_new=not seen)
        return path
    path = run.path("AGOL_EntraID_Status_previous.csv")
    with db.connect() as con:
        if not db.exists(con, "AGOL_EntraID_Status"):
            raise RuntimeError(f"no Entra lookup in {inbox} and none in the database yet")
        con.execute(f"COPY (SELECT * FROM AGOL_EntraID_Status) TO '{path.replace(chr(39), chr(39) * 2)}' (HEADER, DELIMITER ',')")
    run.note(entra_lookup="the lookup already in the database (no new file in the inbox)")
    print("no new Entra lookup in the inbox: using the one already loaded")
    return path


# what each table's rows are told apart by: a row the database already has is never written again or replaced
LIFEBOAT_KEYS = {"LIFEBOAT_Check": ["run_id", "item_id"], "AGOL_Group": ["run_id", "group_id"], "LIFEBOAT_Runs": ["run_id"],
                 "LIFEBOAT_RestoredYears": ["exported_at", "year"],
                 # the deletion ledger (tools/delete_ledger.py, 7 December 2026), handed over with the check's results
                 "DELETE_Set": ["set_id"], "DELETE_Action": ["set_id", "run_id", "target_id", "phase"],
                 "DELETE_Restore": ["run_id", "item_id"], "DELETE_Works": ["set_id", "run_id", "item_id", "phase"],
                 # the audit trail (kubernetes-config#236): each account's and group's verification
                 "LIFEBOAT_AccountCheck": ["run_id", "account"], "LIFEBOAT_GroupCheck": ["run_id", "group_id"]}
# how long a dry run waits for a check made before it to arrive before it is recorded as having none
EVIDENCE_GRACE_DAYS = 2


def freeze_evidence():
    """Copies into DELETE_Evidence, once, the evidence each run of a deletion set relied on (Dan, 7 December 2026, 3A;
    kubernetes-config#236): for every item or account a dry run or live run acted on, the newest check made at or
    before that run, with its SHA-256, so the proof stays with the set after the original is deleted. Append-only: a
    row is never changed. A target with no check before its run gets a row saying so, once EVIDENCE_GRACE_DAYS have
    passed (a check made earlier may still be on its way from the sweep)."""
    with db.connect() as con:
        if not (db.exists(con, "DELETE_Action") and db.exists(con, "LIFEBOAT_Check")):
            return 0
        if not con.execute("SELECT COUNT(*) FROM duckdb_columns() WHERE table_name = 'LIFEBOAT_Check' AND column_name = 'evidence'").fetchone()[0]:
            return 0
        con.execute("""CREATE TABLE IF NOT EXISTS DELETE_Evidence (set_id VARCHAR, run_id VARCHAR, target_kind VARCHAR, target_id VARCHAR,
                       frozen_at TIMESTAMP, check_run_id VARCHAR, checked_at TIMESTAMP, agol_url VARCHAR, lifeboat_url VARCHAR,
                       passed BOOLEAN, evidence VARCHAR, evidence_sha256 VARCHAR, note VARCHAR)""")
        before = con.execute("SELECT COUNT(*) FROM DELETE_Evidence").fetchone()[0]
        todo = """SELECT a.set_id, a.run_id, a.target_kind, a.target_id, a.acted_at FROM DELETE_Action a
                  WHERE NOT EXISTS (SELECT 1 FROM DELETE_Evidence e WHERE e.set_id = a.set_id AND e.run_id = a.run_id AND e.target_id = a.target_id)"""
        con.execute(f"""INSERT INTO DELETE_Evidence
            SELECT set_id, run_id, target_kind, target_id, now(), check_run_id, checked_at, agol_url, lifeboat_url, passed, evidence, evidence_sha256, NULL
            FROM (SELECT t.*, k.run_id AS check_run_id, k.checked_at, k.agol_url, k.lifeboat_url, k.passed, k.evidence, k.evidence_sha256,
                         ROW_NUMBER() OVER (PARTITION BY t.set_id, t.run_id, t.target_id ORDER BY k.checked_at DESC) AS rn
                  FROM ({todo}) t JOIN LIFEBOAT_Check k ON k.item_id = t.target_id AND k.checked_at <= t.acted_at AND k.evidence IS NOT NULL
                  WHERE t.target_kind = 'item') WHERE rn = 1""")
        if db.exists(con, "LIFEBOAT_AccountCheck"):
            con.execute(f"""INSERT INTO DELETE_Evidence
                SELECT set_id, run_id, target_kind, target_id, now(), check_run_id, verified_at, agol_profile_url, lifeboat_profile_url, complete,
                       evidence, evidence_sha256, NULL
                FROM (SELECT t.*, k.run_id AS check_run_id, k.verified_at, k.agol_profile_url, k.lifeboat_profile_url, k.complete, k.evidence,
                             k.evidence_sha256, ROW_NUMBER() OVER (PARTITION BY t.set_id, t.run_id, t.target_id ORDER BY k.verified_at DESC) AS rn
                      FROM ({todo}) t JOIN LIFEBOAT_AccountCheck k ON lower(k.account) = lower(t.target_id) AND k.verified_at <= t.acted_at
                      WHERE t.target_kind = 'account') WHERE rn = 1""")
        con.execute(f"""INSERT INTO DELETE_Evidence
            SELECT set_id, run_id, target_kind, target_id, now(), NULL, NULL, NULL, NULL, NULL, NULL, NULL,
                   'no Lifeboat check with evidence was made before this run'
            FROM ({todo}) t WHERE t.acted_at < now() - INTERVAL {EVIDENCE_GRACE_DAYS} DAY""")
        return con.execute("SELECT COUNT(*) FROM DELETE_Evidence").fetchone()[0] - before


def lifeboat_results(run):
    """The Lifeboat check's results (8 November 2026): each file in the inbox is taken once, and only the rows the
    database does not have yet are added. Nothing is replaced or deleted, so the history of every check is kept.
    The check runs on the workstation (tools/lifeboat_check.py, handed over by 16-send-lifeboat-check.ps1) and, since
    7 December 2026, continuously on the cluster (tools/lifeboat_sweep.py)."""
    # several inboxes may be given, separated by os.pathsep: the workstation's hand-over and the cluster's Lifeboat
    # sweep (tools/lifeboat_sweep.py, 7 December 2026), each on its own disk
    inboxes = (os.environ.get("AGOL_LIFEBOAT_INBOX") or os.path.join(SCRIPT_DIR, "data", "lifeboat-inbox")).split(os.pathsep)
    found = sorted((f for inbox in inboxes if inbox for f in glob.glob(os.path.join(inbox, "*.duckdb"))), key=os.path.getmtime)
    taken = []
    for path in found:
        digest = hashlib.sha256(open(path, "rb").read()).hexdigest()[:16]
        with db.connect() as con:
            con.execute("CREATE TABLE IF NOT EXISTS _meta (key VARCHAR PRIMARY KEY, value VARCHAR)")
            if con.execute("SELECT 1 FROM _meta WHERE key = ?", [f"lifeboat_ingested:{digest}"]).fetchone():
                continue
            con.execute(f"ATTACH '{path.replace(chr(39), chr(39) * 2)}' AS lb (READ_ONLY)")
            added = {}
            try:
                for t, keys in LIFEBOAT_KEYS.items():
                    if not con.execute("SELECT COUNT(*) FROM duckdb_tables() WHERE database_name = 'lb' AND table_name = ?", [t]).fetchone()[0]:
                        continue
                    # not db.exists: with the inbox file attached, that finds its table as well
                    if not con.execute("SELECT COUNT(*) FROM duckdb_tables() WHERE database_name = current_database() AND table_name = ?", [t]).fetchone()[0]:
                        con.execute(f"CREATE TABLE {db.q(t)} AS SELECT * FROM lb.{db.q(t)} LIMIT 0")
                    have = {c for (c,) in con.execute(f"SELECT column_name FROM duckdb_columns() WHERE database_name = current_database() AND table_name = ?", [t]).fetchall()}
                    for c, typ in con.execute("SELECT column_name, data_type FROM duckdb_columns() WHERE database_name = 'lb' AND table_name = ?", [t]).fetchall():
                        if c not in have:   # a column a newer check added
                            con.execute(f"ALTER TABLE {db.q(t)} ADD COLUMN {db.q(c)} {typ}")
                    on = " AND ".join(f"o.{db.q(k)} IS NOT DISTINCT FROM n.{db.q(k)}" for k in keys)
                    before = con.execute(f"SELECT COUNT(*) FROM {db.q(t)}").fetchone()[0]
                    con.execute(f"INSERT INTO {db.q(t)} BY NAME SELECT n.* FROM lb.{db.q(t)} n WHERE NOT EXISTS (SELECT 1 FROM {db.q(t)} o WHERE {on})")
                    added[t] = con.execute(f"SELECT COUNT(*) FROM {db.q(t)}").fetchone()[0] - before
            finally:
                con.execute("DETACH lb")
            con.execute("INSERT OR REPLACE INTO _meta VALUES (?, ?)", [f"lifeboat_ingested:{digest}", f"{path} at {datetime.datetime.now():%Y-%m-%d %H:%M}"])
        print(f"Lifeboat check results from {os.path.basename(path)}: added {added}")
        taken.append(os.path.basename(path))
    frozen = freeze_evidence()
    if frozen:
        print(f"deletion ledger: evidence frozen for {frozen} targets (DELETE_Evidence)")
    run.note(lifeboat_results=taken, evidence_frozen=frozen)
    return taken


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--skip-groups", action="store_true", help="use the newest group inventory instead of a new one")
    parser.add_argument("--groups", action="store_true",
                        help="take a new group inventory now, even if the newest is less than a week old (D-0207)")
    parser.add_argument("--members-csv", help="load this member report instead of fetching the newest (tests)")
    parser.add_argument("--items-csv", help="load this item report instead of fetching the newest (tests)")
    parser.add_argument("--mqs-csv", help="use this directory (MQS) lookup instead of a new one (tests)")
    parser.add_argument("--dashboards-only", action="store_true",
                        help="only rebuild the site's data from what the database holds, and publish it (no ArcGIS Online)")
    parser.add_argument("--handover-only", action="store_true",
                        help="only take in the Lifeboat and ledger hand-over and publish (no dashboards, no ArcGIS Online)")
    parser.add_argument("--dependencies-only", action="store_true",
                        help="only the item dependencies (new and changed items) and publish, at any time (Dan, 8 December 2026)")
    parser.add_argument("--minutes", type=float, help="with --dependencies-only: a time cap (default: none, until done; it "
                        "always stops starting new items at 06:15, before the 06:30 daily run)")
    args = parser.parse_args()
    if args.dependencies_only:
        return dependencies_only(args.minutes)
    if args.dashboards_only:
        return rebuild_dashboards()
    if args.handover_only:
        return take_handover()

    try:
        with Run(None, "daily") as run:
            os.environ["AGOL_RUN_ID"] = run.run_id   # every step records itself under this run and writes into its folder
            started = datetime.datetime.now()
            step("read-only-check", ["tools/check_read_only.py"], run)   # first, before anything is read
            groups = run.path("groups")
            found = sorted(glob.glob(os.path.join(db.reports_dir(), "runs", "**", "groups", "groups.csv"), recursive=True), key=os.path.getmtime)
            newest_groups = (os.path.dirname(found[-1]), datetime.datetime.fromtimestamp(os.path.getmtime(found[-1]))) if found else None
            force = args.groups or os.environ.get("AGOL_GROUPS_FORCE", "").strip() in ("1", "true", "yes")
            reuse = groups_to_reuse(newest_groups, datetime.datetime.now(), groups_every_days(), force, args.skip_groups)
            if reuse:
                groups = reuse[0]
                why = "--skip-groups" if args.skip_groups else f"weekly: a new one when it is {groups_every_days()} days old"
                print(f"groups: reusing inventory from {reuse[1]:%Y-%m-%d %H:%M} ({why}): {groups}", flush=True)
            else:
                step("groups", ["tools/group_inventory.py", "--out", groups], run)

            catalog = ["TAMU_AGOL_Catalog.py", "--entraid-csv", entra_lookup(run)]
            if args.members_csv and args.items_csv:
                catalog += ["--members-csv", args.members_csv, "--items-csv", args.items_csv]
            if args.mqs_csv:
                catalog += ["--mqs-csv", args.mqs_csv]
            step("catalog", catalog, run)
            # what every item depends on (kubernetes-config#279): only new and changed items, capped per run
            step("dependencies", ["tools/item_dependencies.py", "--max-minutes", os.environ.get("AGOL_DEPS_MINUTES") or "90"], run, show=True)
            # credits (kubernetes-config#312): the balance, each account's use per day, the credit reports. Its failure
            # does not stop the run: nothing after it reads these tables
            try:
                step("credits", ["tools/credits.py"], run, show=True)
            except RuntimeError as e:
                print(f"  credits: failed, the run goes on ({str(e).splitlines()[0]})", flush=True)

            step("deletestatus", ["TAMU_AGOL_DeleteStatus.py", "--dry-run"], run)
            changes = os.path.join(run.dir, "deletestatus-dryrun", "DeleteStatus_changes.csv")
            removal = run.path("removal")
            step("removal", ["tools/removal_summary.py", "--changes", changes, "--out", removal], run)
            # --again: a rerun on the same report date adds its own snapshot, and the site uses the newest, so a change
            # such as a new account link shows at once; earlier snapshots are kept (Dan, 22 October 2026)
            step("snapshot", ["dashboard/build_dashboard_data.py", "--again", "--groups", groups, "--out", run.path("dashboard-data"), "--changes", changes,
                              "--removal-summary", os.path.join(removal, "removal_summary.csv")], run)
            step("dashboards", ["dashboard/build_full_dashboard.py", "--removal-summary", os.path.join(removal, "removal_summary.csv"),
                                "--groups", groups], run)
            lifeboat_results(run)

            status = {"run_id": run.run_id, "started": started.isoformat(timespec="seconds"),
                      "finished": datetime.datetime.now().isoformat(timespec="seconds"), "groups": groups}
            os.makedirs(db.output_dir(), exist_ok=True)
            json.dump(status, open(os.path.join(db.output_dir(), "last_run.json"), "w"), indent=1)
            run.note(**status)
            print(f"daily run {run.run_id} finished in {(datetime.datetime.now() - started).seconds // 60} min")

    finally:
        publish_final()


def publish_final():
    """Once more after a run is marked succeeded or failed, so the site's RUNS shows how it ended (the copies after
    each step see the run still "running"). After a failure the site keeps the last good data and shows the failed run."""
    to_postgres("the end of the run", full=True)   # the run's status, anything written between steps, and every site table once
    compare_sweep()


def compare_sweep():
    """The sweep's results in Postgres against what the hand-over delivered (tools/pg_compare_sweep.py, #289 phase 3):
    recorded each run, so the inbox can be retired once they have agreed for a week. Never stops the run."""
    if not agol_pg.configured():
        return
    try:
        sys.path.insert(0, os.path.join(SCRIPT_DIR, "tools"))
        import pg_compare_sweep as pcs
        with agol_pg.connect("agol compare sweep") as c:
            print("  " + pcs.report(pcs.compare(c)), flush=True)
            # and the deletion ledger the workstation copies into Postgres (#289 phase 5, D-0182 3A)
            print("  " + pcs.report(pcs.compare_ledger(c), "ledger"), flush=True)
    except Exception as e:
        print(f"  sweep against hand-over: not compared ({str(e)[:200]})", flush=True)


def groups_every_days():
    """How old the newest group inventory may be before a run takes a new one (AGOL_GROUPS_EVERY_DAYS, default 7)."""
    try:
        return max(0.0, float(os.environ.get("AGOL_GROUPS_EVERY_DAYS", "7")))
    except ValueError:
        return 7.0


def groups_to_reuse(newest_groups, now, every_days, force=False, skip=False):
    """(folder, taken at) of the inventory to reuse, or None to take a new one (D-0207, kubernetes-config#360).
    newest_groups: (folder, taken at) of the newest inventory, or None. --skip-groups always reuses (and fails without
    one); force always takes a new one; otherwise reuse while it is younger than every_days."""
    if skip:
        if not newest_groups:
            raise RuntimeError("--skip-groups: no earlier group inventory found")
        return newest_groups
    if force or not newest_groups:
        return None
    return newest_groups if (now - newest_groups[1]) < datetime.timedelta(days=every_days) else None


def newest(pattern):
    found = sorted(glob.glob(os.path.join(db.reports_dir(), "runs", *pattern), recursive=True), key=os.path.getmtime)
    if not found:
        raise RuntimeError(f"nothing found for {'/'.join(pattern)} under the run folders")
    return found[-1]


def rebuild_dashboards():
    """--dashboards-only (22 October 2026): rebuild the site's data from what the database already holds (the newest
    snapshot, removal summary and group inventory) and publish it. It reads nothing from ArcGIS Online, the
    directory or Entra, so it takes minutes, not a full run: for a change to how the dashboards are built."""
    try:
        with Run(None, "dashboards") as run:
            os.environ["AGOL_RUN_ID"] = run.run_id
            started = datetime.datetime.now()
            groups = os.path.dirname(newest(("**", "groups", "groups.csv")))
            removal = newest(("**", "removal", "removal_summary.csv"))
            step("dashboards", ["dashboard/build_full_dashboard.py", "--removal-summary", removal, "--groups", groups], run)
            lifeboat_results(run)
            run.note(groups=groups, removal_summary=removal)
            print(f"dashboards rebuilt in {(datetime.datetime.now() - started).seconds // 60} min, from {groups} and {removal}")
    finally:
        publish_final()


def dependencies_only(minutes=None):
    """--dependencies-only: the item dependencies (tools/item_dependencies.py, new and changed items) and publish, started by
    hand whenever the maintainer wants (18-item-dependencies.ps1), not only in the 06:30 run. Read-only in ArcGIS Online."""
    try:
        with Run(None, "dependencies") as run:
            os.environ["AGOL_RUN_ID"] = run.run_id
            step("read-only-check", ["tools/check_read_only.py"], run)
            # no cap: every item (Dan, 8 December 2026: "We need to run the whole thing so why would we put a limit?");
            # only out of the way of the 06:30 run, which needs the same database. Saved every 200 items, so nothing is lost.
            step("dependencies", ["tools/item_dependencies.py", "--max-minutes", str(minutes or 0), "--stop-before", "06:15"], run, show=True)
    finally:
        publish_final()


def take_handover():
    """--handover-only (Dan, 7 December 2026, kubernetes-config#259): the Lifeboat check's and the deletion ledger's
    hand-over files taken in, then copied to Postgres. build_full_dashboard.py reads none of the LIFEBOAT_* or DELETE_* tables
    (the site reads them live, dashboard/queries.py), so after a hand-over its 7 minutes change nothing."""
    try:
        with Run(None, "handover") as run:
            os.environ["AGOL_RUN_ID"] = run.run_id
            started = datetime.datetime.now()
            taken = lifeboat_results(run)
            print(f"hand-over taken in in {(datetime.datetime.now() - started).seconds} s: {len(taken)} file(s)")
    finally:
        publish_final()


if __name__ == "__main__":
    main()
