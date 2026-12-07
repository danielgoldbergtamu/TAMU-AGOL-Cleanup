"""Publishes the website's read-only copy of the database: only the tables the site reads, into the site folder.

The daily job runs this last, after the dashboards are built. The website (web/app.py) opens the copy read-only;
it never sees the job's own database, which only the job may write (DuckDB allows a single writer).

What goes in: the snapshots (SNAP_*), the newest member and item reports, RUNS, the person tables the dashboard
names people from (HIST_Supervisors, HIST_AccountNetIDs, HIST_PersonNames), the account pages the builder writes
(DASH_*), the Lifeboat check's results (LIFEBOAT_*, AGOL_Group), plus the STATUS_CHANGES view. The rest of the history, and the raw directory and Entra lookups, stay with the job.

The copy is written beside its final name and moved into place, so the site never opens a half-written file.

    python tools/publish_serving_db.py            # writes <AGOL_OUTPUT_DIR>/agol-serve.duckdb
"""
import argparse
import os
import sys

import duckdb

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
from dotenv import load_dotenv  # noqa: E402
load_dotenv(os.path.join(REPO, ".env"), override=False)
import agol_db as db  # noqa: E402
sys.path.insert(0, os.path.join(REPO, "dashboard"))
from build_dashboard_data import STATUS_CHANGES_VIEW, STUDENT_CHANGES_VIEW  # noqa: E402

SERVE_NAME = "agol-serve.duckdb"
TABLES = ["SNAP_MemberStatus", "SNAP_UnitUsage", "SNAP_RemovalSummary", "RUNS",
          "HIST_Supervisors", "HIST_AccountNetIDs", "HIST_PersonNames", "_meta",
          # the account pages, written by dashboard/build_full_dashboard.py
          "DASH_Account", "DASH_AccountItems", "DASH_Names", "DASH_ArcgisLogins", "DASH_PersonOf", "DASH_GroupList", "DASH_ViewData", "DASH_Scope", "DASH_Item", "DASH_Contact",
          # the Lifeboat check's results, for the backup review page (pipeline_daily.lifeboat_results)
          "LIFEBOAT_Check", "AGOL_Group", "LIFEBOAT_Runs", "LIFEBOAT_RestoredYears",
          # the deletion ledger: why each set was removed, and what happened to each item (7 December 2026)
          "DELETE_Set", "DELETE_Action"]
NEWEST = ["OrganizationMembers_", "OrganizationItems_"]
# How long a removed item or account stays in the Lifeboat before it may be removed from there too (Dan, 7 December
# 2026: "180 days"). The site only lists what has reached it; nothing is removed from the Lifeboat by this project
# without a set in the deletion ledger and the maintainer's written approval.
LIFEBOAT_HOLD_DAYS = 180
# What has left ArcGIS Online and has a copy in the Lifeboat (Dan, 7 December 2026: "show via the dashboard when they
# were removed from AGOL, and why, so that after some amount of time, we can remove them from the lifeboat as well";
# only what is in the Lifeboat counts: "We do not need to worry about what happens to data that are not included in
# the backup"). An item or account is gone when the newest snapshot no longer has it: last seen is its last snapshot,
# gone by the next. The reason is its set's in the deletion ledger, or "removed outside the cleanup".
REMOVED_SQL = """
CREATE TABLE serve.REMOVED_Record AS
WITH days AS (SELECT DISTINCT d FROM (SELECT last_seen AS d FROM job.HIST_OrganizationItems UNION SELECT last_seen FROM job.HIST_OrganizationMembers)),
newest AS (SELECT MAX(d) AS d FROM days),
lb AS (SELECT * FROM job.LIFEBOAT_Check QUALIFY ROW_NUMBER() OVER (PARTITION BY item_id ORDER BY checked_at DESC) = 1),
live AS ({live}),
items AS (
  SELECT 'item' AS kind, "Item ID" AS id, arg_max("Title", last_seen) AS title, arg_max("Item Type", last_seen) AS item_type,
         arg_max("Owner", last_seen) AS owner, MAX(last_seen) AS last_seen,
         arg_max(COALESCE(TRY_CAST("Feature Storage Size" AS DOUBLE), 0) / 1024.0, last_seen) AS feature_gb,
         arg_max(COALESCE(TRY_CAST("File Storage Size" AS DOUBLE), 0) / 1024.0, last_seen) AS file_gb
  FROM job.HIST_OrganizationItems GROUP BY "Item ID"),
accounts AS (
  SELECT 'account' AS kind, lower("Username") AS id, NULL AS title, 'account' AS item_type, lower("Username") AS owner,
         MAX(last_seen) AS last_seen, NULL::DOUBLE AS feature_gb, NULL::DOUBLE AS file_gb
  FROM job.HIST_OrganizationMembers GROUP BY lower("Username")),
gone AS (SELECT * FROM (SELECT * FROM items UNION ALL BY NAME SELECT * FROM accounts) WHERE last_seen < (SELECT d FROM newest))
SELECT g.kind, g.id, g.title, g.item_type, g.owner, g.last_seen,
       COALESCE(CAST(lv.acted_at AS DATE), (SELECT MIN(d) FROM days WHERE d > g.last_seen)) AS removed_by,
       COALESCE(lv.reason_code, 'removed outside the cleanup') AS reason_code, lv.reason_text, lv.set_id,
       g.feature_gb, g.file_gb,
       CASE WHEN g.kind = 'item' THEN CASE WHEN lb.passed THEN 'confirmed' WHEN lb.found THEN 'failed' END
            ELSE (SELECT COUNT(*) FILTER (WHERE x.found) || ' items in the Lifeboat' FROM lb x WHERE lower(x.item_owner) = g.id) END AS lifeboat_state,
       {sub} AS owner_substituted, {lbo} AS lifeboat_owner,
       CAST(COALESCE(CAST(lv.acted_at AS DATE), (SELECT MIN(d) FROM days WHERE d > g.last_seen)) + INTERVAL {hold} DAY AS DATE) AS lifeboat_release_on
FROM gone g
LEFT JOIN lb ON g.kind = 'item' AND lb.item_id = g.id
LEFT JOIN live lv ON lv.target_id = g.id
WHERE lv.set_id IS NOT NULL
   OR (g.kind = 'item' AND lb.found)
   OR (g.kind = 'account' AND EXISTS (SELECT 1 FROM lb x WHERE lower(x.item_owner) = g.id AND x.found))
"""



def main():
    parser = argparse.ArgumentParser(description="Publish the website's read-only copy of the database.")
    parser.add_argument("--out", help=f"file to write (default: <AGOL_OUTPUT_DIR>/{SERVE_NAME})")
    args = parser.parse_args()
    dest = args.out or os.path.join(db.output_dir(), SERVE_NAME)
    os.makedirs(os.path.dirname(os.path.abspath(dest)), exist_ok=True)
    tmp = dest + ".tmp"
    for leftover in (tmp, tmp + ".wal"):
        if os.path.exists(leftover):
            os.remove(leftover)

    with db.connect(read_only=True) as con:
        names = [t for t in TABLES if db.exists(con, t)] + [n for n in (db.newest(con, p) for p in NEWEST) if n]
    # an in-memory connection reads the job's database (read-only) and writes the copy
    with duckdb.connect() as con:
        con.execute(f"ATTACH '{db.db_path()}' AS job (READ_ONLY)")
        con.execute(f"ATTACH '{tmp}' AS serve")
        for name in names:
            con.execute(f"CREATE TABLE serve.{db.q(name)} AS SELECT * FROM job.{db.q(name)}")
        if "LIFEBOAT_Check" in names:   # each item's latest Lifeboat check, for the flag beside every item (7 Dec 2026)
            lb_cols = {c_ for (c_,) in con.execute("SELECT column_name FROM duckdb_columns() WHERE database_name = 'job' AND table_name = 'LIFEBOAT_Check'").fetchall()}
            # held under another account in the Lifeboat, as its owner has none there (check version 10, 7 Dec 2026)
            sub = "COALESCE(owner_substituted, false)" if "owner_substituted" in lb_cols else "false"
            lbo = "lifeboat_owner" if "lifeboat_owner" in lb_cols else "NULL::VARCHAR"
            con.execute(f"""CREATE TABLE serve.LIFEBOAT_Latest AS
                SELECT item_id, CASE WHEN passed THEN 'confirmed' WHEN found = false THEN 'missing' ELSE 'failed' END AS state,
                       checked_at, backup_year, {sub} AS owner_substituted, {lbo} AS lifeboat_owner
                FROM job.LIFEBOAT_Check QUALIFY ROW_NUMBER() OVER (PARTITION BY item_id ORDER BY checked_at DESC) = 1""")
            if "HIST_OrganizationItems" in {t for (t,) in con.execute("SELECT table_name FROM duckdb_tables() WHERE database_name = 'job'").fetchall()}:
                live = ("""SELECT a.target_id, a.set_id, s.reason_code, s.reason_text, a.acted_at FROM job.DELETE_Action a
                           JOIN job.DELETE_Set s USING (set_id) WHERE a.phase = 'live' AND a.result = 'done'
                           QUALIFY ROW_NUMBER() OVER (PARTITION BY a.target_id ORDER BY a.acted_at DESC) = 1"""
                        if "DELETE_Action" in names else
                        "SELECT NULL::VARCHAR AS target_id, NULL::VARCHAR AS set_id, NULL::VARCHAR AS reason_code, "
                        "NULL::VARCHAR AS reason_text, NULL::TIMESTAMP AS acted_at WHERE false")
                con.execute(REMOVED_SQL.format(live=live, hold=LIFEBOAT_HOLD_DAYS,
                                               sub="CASE WHEN g.kind = 'item' THEN COALESCE(lb.owner_substituted, false) ELSE false END" if "owner_substituted" in lb_cols else "false",
                                               lbo="lb.lifeboat_owner" if "lifeboat_owner" in lb_cols else "NULL::VARCHAR"))
        con.execute("USE serve")
        con.execute(STATUS_CHANGES_VIEW)
        if "dir_found" in [c_[0] for c_ in con.execute("SELECT column_name FROM information_schema.columns WHERE table_catalog = 'serve' AND table_name = 'SNAP_MemberStatus'").fetchall()]:
            con.execute(STUDENT_CHANGES_VIEW)
        con.execute("USE memory")
        con.execute("DETACH serve")
    os.replace(tmp, dest)
    print(f"published {dest}: {len(names)} tables ({', '.join(names)}), {os.path.getsize(dest) / 1e6:.1f} MB")


if __name__ == "__main__":
    main()
