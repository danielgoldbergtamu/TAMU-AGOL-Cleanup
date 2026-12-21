"""Builds, in plain Postgres SQL, the tables the site derives from the job's tables: phase 4 of the move to one
database (kubernetes-config#289; Dan, 8 December 2026, D-0181: "1a").

Why: the site used to read a DuckDB copy that tools/publish_serving_db.py (removed in phase 6, D-0184) published at the end of each run, with a few
tables worked out on the way. Phase 4 has the site read Postgres, where the job's tables arrive after each step
(agol_pg_sync, phase 3, in schema public, names in lower case). The worked-out tables are built here, from those, in
schema "site", the same as publish_serving_db.py builds them in DuckDB (each one says which it follows):

  lifeboat_latest    each item's newest Lifeboat check: confirmed, failed or missing (the flag beside every item)
  lifeboat_evidence  each item's newest check with its evidence, for the restored years only
  removed_record     what has left ArcGIS Online and has a copy in the Lifeboat, when and why
  entra_membership   every Entra group each account has been seen in, first and last seen, held now or not
  entra_group        each group's name, current-affiliation or not, members now and lost by classification
  status_changes     each member's change of classification, unit or projected status between snapshot dates
  student_changes    each student's change between capture days

They are tables, not views: the copy replaces the tables they read, which a view would stop. All are built in schema
site_build and swapped in for site in one transaction, so a page never sees half of them. A table whose sources are
not there yet is left out, as publish_serving_db.py does.

Reads and writes only Postgres; nothing from or to ArcGIS Online. Connection: the PG* variables (agol_pg).

    python tools/pg_site_tables.py
"""
import os
import re
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import agol_pg  # noqa: E402

# the columns the site's pages join on or pick by (kubernetes-config#347)
SITE_INDEXES = {"lifeboat_latest": ["item_id"], "lifeboat_evidence": ["item_id"], "entra_membership": ["key", "group_id"]}

LIFEBOAT_HOLD_DAYS = 180   # as tools/publish_serving_db.py (Dan, 7 December 2026: "180 days")

LATEST = """
CREATE TABLE {S}.lifeboat_latest AS
SELECT DISTINCT ON (item_id) item_id,
       CASE WHEN passed THEN 'confirmed' WHEN found = false THEN 'missing' ELSE 'failed' END AS state,
       checked_at, backup_year, {sub} AS owner_substituted, {lbo} AS lifeboat_owner
FROM {J}.lifeboat_check ORDER BY item_id, checked_at DESC"""

EVIDENCE = """
CREATE TABLE {S}.lifeboat_evidence AS
SELECT DISTINCT ON (item_id) item_id, run_id, checked_at, agol_url, lifeboat_url, passed, evidence, evidence_sha256
FROM {J}.lifeboat_check WHERE evidence IS NOT NULL {years} ORDER BY item_id, checked_at DESC"""

# publish_serving_db.REMOVED_SQL. arg_max(x, last_seen) is (array_agg(x ORDER BY last_seen DESC))[1]; the Lifeboat count
# of each gone account is grouped once (lb_owner) rather than counted per account.
REMOVED = """
CREATE TABLE {S}.removed_record AS
WITH days AS (SELECT DISTINCT d FROM (SELECT last_seen AS d FROM {J}.hist_organizationitems
                                      UNION SELECT last_seen FROM {J}.hist_organizationmembers) x),
newest AS (SELECT MAX(d) AS d FROM days),
lb AS (SELECT DISTINCT ON (item_id) {lbcols} FROM {J}.lifeboat_check ORDER BY item_id, checked_at DESC),
lb_owner AS (SELECT lower(item_owner) AS owner, COUNT(*) FILTER (WHERE found) AS found FROM lb GROUP BY 1),
live AS ({live}),
items AS (
  SELECT 'item'::text AS kind, "item id" AS id, (array_agg(title ORDER BY last_seen DESC))[1] AS title,
         (array_agg("item type" ORDER BY last_seen DESC))[1] AS item_type, (array_agg(owner ORDER BY last_seen DESC))[1] AS owner,
         MAX(last_seen) AS last_seen,
         (array_agg(COALESCE("feature storage size", 0) / 1024.0 ORDER BY last_seen DESC))[1] AS feature_gb,
         (array_agg(COALESCE("file storage size", 0) / 1024.0 ORDER BY last_seen DESC))[1] AS file_gb
  FROM {J}.hist_organizationitems GROUP BY "item id"),
accounts AS (
  SELECT 'account'::text AS kind, lower(username) AS id, NULL::text AS title, 'account'::text AS item_type,
         lower(username) AS owner, MAX(last_seen) AS last_seen, NULL::double precision AS feature_gb, NULL::double precision AS file_gb
  FROM {J}.hist_organizationmembers GROUP BY lower(username)),
gone AS (SELECT * FROM (SELECT * FROM items UNION ALL SELECT * FROM accounts) u
         WHERE last_seen < (SELECT d FROM newest) OR id IN (SELECT target_id FROM live))
SELECT g.kind, g.id, g.title, g.item_type, g.owner, g.last_seen,
       COALESCE(CAST(lv.acted_at AS date), (SELECT MIN(d) FROM days WHERE d > g.last_seen)) AS removed_by,
       COALESCE(lv.reason_code, 'removed outside the cleanup') AS reason_code, lv.reason_text, lv.set_id,
       g.feature_gb, g.file_gb,
       CASE WHEN g.kind = 'item' THEN CASE WHEN lb.passed THEN 'confirmed' WHEN lb.found THEN 'failed' END
            ELSE COALESCE(lo.found, 0) || ' items in the Lifeboat' END AS lifeboat_state,
       {sub} AS owner_substituted, {lbo} AS lifeboat_owner,
       COALESCE(CAST(lv.acted_at AS date), (SELECT MIN(d) FROM days WHERE d > g.last_seen)) + {hold} AS lifeboat_release_on
FROM gone g
LEFT JOIN lb ON g.kind = 'item' AND lb.item_id = g.id
LEFT JOIN lb_owner lo ON g.kind = 'account' AND lo.owner = g.id
LEFT JOIN live lv ON lv.target_id = g.id
WHERE lv.set_id IS NOT NULL OR (g.kind = 'item' AND lb.found) OR (g.kind = 'account' AND COALESCE(lo.found, 0) > 0)"""

LIVE = """SELECT DISTINCT ON (a.target_id) a.target_id, a.set_id, s.reason_code, s.reason_text, a.acted_at
          FROM {J}.delete_action a JOIN {J}.delete_set s USING (set_id)
          WHERE a.phase = 'live' AND a.result IN ('done', 'deleted') ORDER BY a.target_id, a.acted_at DESC"""
NO_LIVE = ("SELECT NULL::text AS target_id, NULL::text AS set_id, NULL::text AS reason_code, NULL::text AS reason_text, "
           "NULL::timestamp AS acted_at WHERE false")

# publish_serving_db.MEMBERSHIP_SQL
MEMBERSHIP = """
CREATE TABLE {S}.entra_membership AS
WITH snaps AS ({snaps}),
m AS (SELECT key, lower(trim(g)) AS group_id, first_seen, last_seen FROM snaps, unnest(string_to_array(groups, ',')) g),
now AS (SELECT DISTINCT lower(username) AS key, lower(trim(g)) AS group_id
        FROM {J}.agol_entraid_status, unnest(string_to_array(groups, ',')) g WHERE COALESCE(groups, '') <> ''),
newest AS (SELECT MAX(CAST(updated_date AS date)) AS d FROM {J}.agol_entraid_status)
SELECT m.key, m.group_id, MIN(m.first_seen) AS first_seen, MAX(m.last_seen) AS last_seen, bool_or(now.key IS NOT NULL) AS held_now
FROM m LEFT JOIN now ON now.key = m.key AND now.group_id = m.group_id
WHERE m.group_id <> '' GROUP BY m.key, m.group_id
HAVING bool_or(now.key IS NOT NULL) OR MAX(m.last_seen) < (SELECT d FROM newest)"""
SNAPS_NOW = ("SELECT lower(username) AS key, groups, CAST(updated_date AS date) AS first_seen, CAST(updated_date AS date) AS last_seen "
             "FROM {J}.agol_entraid_status WHERE COALESCE(groups, '') <> ''")
SNAPS_HIST = (" UNION ALL SELECT lower(username), groups, first_seen, last_seen FROM {J}.hist_entraid_status "
              "WHERE COALESCE(groups, '') <> ''")

# publish_serving_db.GROUP_SQL
GROUP = """
CREATE TABLE {S}.entra_group AS
WITH names AS ({names}),
cur AS (SELECT * FROM (VALUES {current}) v(group_id, name)),
mem AS (SELECT m.*, a.classification FROM {S}.entra_membership m JOIN {J}.dash_account a ON a.key = m.key)
SELECT mem.group_id, COALESCE(n.name, cur.name) AS name, cur.group_id IS NOT NULL AS current_group,
       COUNT(*) FILTER (WHERE held_now) AS members_now,
       COUNT(*) FILTER (WHERE held_now AND classification = 'current') AS current_now,
       COUNT(*) FILTER (WHERE held_now AND classification <> 'current') AS not_current_now,
       COUNT(*) FILTER (WHERE NOT held_now) AS lost,
       MIN(first_seen) AS first_seen, MAX(last_seen) FILTER (WHERE NOT held_now) AS last_lost
FROM mem LEFT JOIN names n ON n.group_id = mem.group_id LEFT JOIN cur ON cur.group_id = mem.group_id
GROUP BY 1, 2, 3"""
NAMES = "SELECT lower(groupid) AS group_id, (array_agg(name ORDER BY lastseen DESC))[1] AS name FROM {J}.hist_entragroupnames GROUP BY 1"
NO_NAMES = "SELECT NULL::text AS group_id, NULL::text AS name WHERE false"

# build_dashboard_data.STATUS_CHANGES_VIEW
STATUS_CHANGES = """
CREATE TABLE {S}.status_changes AS
WITH latest AS (
    SELECT s.* FROM {J}.snap_memberstatus s
    JOIN (SELECT as_of, MAX(run_id) AS run_id FROM {J}.snap_memberstatus GROUP BY as_of) m ON m.as_of = s.as_of AND m.run_id = s.run_id),
ordered AS (
    SELECT s.*,
           LAG(as_of)            OVER w AS prev_as_of,
           LAG(classification)   OVER w AS prev_classification,
           LAG(unit)             OVER w AS prev_unit,
           LAG(projected_status) OVER w AS prev_projected_status
    FROM latest s WINDOW w AS (PARTITION BY username ORDER BY as_of, run_id))
SELECT username, prev_as_of AS changed_after, as_of AS changed_by,
       prev_classification, classification, prev_unit, unit, prev_projected_status, projected_status,
       feature_gb, items, run_id
FROM ordered
WHERE prev_as_of IS NOT NULL
  AND (COALESCE(prev_classification, '') <> COALESCE(classification, '')
       OR COALESCE(prev_unit, '') <> COALESCE(unit, '')
       OR COALESCE(prev_projected_status, -1) <> COALESCE(projected_status, -1))"""

# build_dashboard_data.STUDENT_CHANGES_VIEW
STUDENT_CHANGES = """
CREATE TABLE {S}.student_changes AS
WITH captured AS (
    SELECT s.*, to_date(left(s.run_id, 8), 'YYYYMMDD') AS captured_on FROM {J}.snap_memberstatus s
    WHERE s.dir_found IS NOT NULL),
latest AS (
    SELECT c.* FROM captured c
    JOIN (SELECT captured_on, MAX(run_id) AS run_id FROM captured GROUP BY captured_on) m ON m.captured_on = c.captured_on AND m.run_id = c.run_id),
ordered AS (
    SELECT l.*,
           LAG(captured_on)        OVER w AS prev_captured_on,
           LAG(dir_classification) OVER w AS prev_dir_classification,
           LAG(dir_affiliation)    OVER w AS prev_dir_affiliation,
           LAG(dir_major)          OVER w AS prev_dir_major,
           LAG(dir_college)        OVER w AS prev_dir_college,
           LAG(dir_department)     OVER w AS prev_dir_department,
           LAG(entra_status)       OVER w AS prev_entra_status,
           LAG(classification)     OVER w AS prev_classification
    FROM latest l WINDOW w AS (PARTITION BY lower(trim(username)) ORDER BY captured_on))
SELECT username, prev_captured_on AS changed_after, captured_on AS changed_by,
       prev_dir_classification, dir_classification, prev_dir_affiliation, dir_affiliation,
       prev_dir_major, prev_dir_college, prev_dir_department, dir_major, dir_college, dir_department,
       dir_degree_awarded, prev_entra_status, entra_status, entra_department,
       prev_classification, classification, items, feature_gb, run_id
FROM ordered
WHERE prev_captured_on IS NOT NULL AND COALESCE(prev_dir_classification, '') <> ''
  AND (COALESCE(prev_dir_classification, '') <> COALESCE(dir_classification, '')
       OR COALESCE(prev_entra_status, '') <> COALESCE(entra_status, '')
       OR COALESCE(prev_classification, '') <> COALESCE(classification, ''))"""


def _reads(*templates):
    return frozenset(re.findall(r"\{J\}\.([a-z_0-9]+)", " ".join(templates)))


# The job's tables each site table is built from, read off its SQL (kubernetes-config#360, D-0207): after a step, only
# the site tables whose sources that step copied are built again. entra_group is built from entra_membership, so the two
# are one unit.
SOURCES = {
    "lifeboat_latest": _reads(LATEST),
    "lifeboat_evidence": _reads(EVIDENCE) | {"lifeboat_restoredyears"},
    "removed_record": _reads(REMOVED, LIVE),
    "entra_membership": _reads(MEMBERSHIP, SNAPS_NOW, SNAPS_HIST, GROUP, NAMES),
    "entra_group": _reads(MEMBERSHIP, SNAPS_NOW, SNAPS_HIST, GROUP, NAMES),
    "status_changes": _reads(STATUS_CHANGES),
    "student_changes": _reads(STUDENT_CHANGES),
}


def wanted(changed):
    """The site tables to build again when the job's tables in changed were copied or dropped (any case); all of them
    when changed is None."""
    if changed is None:
        return set(SOURCES)
    names = {str(n).lower() for n in changed}
    return {t for t, src in SOURCES.items() if src & names}


def lit(v):
    return "'" + str(v).replace("'", "''") + "'"


def build(c, current_groups=(), job="public", site="site", quiet=False, changed=None):
    """Builds every table it can into <site>_build, then swaps it in for <site>. c: a psycopg connection (autocommit)
    that may write. current_groups: [(name, id)] of the reviewed current-affiliation groups (agol_db.current_groups).
    changed: the job's tables just copied or dropped; only the site tables built from them are built again, and
    swapped in one by one, the others kept (kubernetes-config#360). None: all of them, the schema replaced whole.
    Returns {table: rows}. Raises on failure (the caller decides whether that stops it)."""
    t0 = time.time()
    J, B = job, f"{site}_build"
    todo = wanted(changed)
    if changed is not None and not c.execute("SELECT 1 FROM information_schema.schemata WHERE schema_name = %s", (site,)).fetchone():
        todo = wanted(None)   # nothing built yet: all of them
    whole = todo == wanted(None)
    if not todo:
        if not quiet:
            print("  postgres site tables: none built from what changed", flush=True)
        return {}
    have = {}
    for t, col in c.execute("SELECT table_name, column_name FROM information_schema.columns WHERE table_schema = %s", (J,)).fetchall():
        have.setdefault(t, set()).add(col)
    fmt = dict(J=J, S=B)
    built = []
    c.execute(f"DROP SCHEMA IF EXISTS {B} CASCADE")
    c.execute(f"CREATE SCHEMA {B}")
    lb = have.get("lifeboat_check", set())
    if lb:
        sub = "COALESCE(owner_substituted, false)" if "owner_substituted" in lb else "false"
        lbo = "lifeboat_owner" if "lifeboat_owner" in lb else "NULL::text"
        if "lifeboat_latest" in todo:
            c.execute(LATEST.format(sub=sub, lbo=lbo, **fmt))
            built.append("lifeboat_latest")
        if "evidence" in lb and "lifeboat_evidence" in todo:
            years = (f"AND backup_year IN (SELECT DISTINCT year FROM {J}.lifeboat_restoredyears)"
                     if "lifeboat_restoredyears" in have else "")
            c.execute(EVIDENCE.format(years=years, **fmt))
            built.append("lifeboat_evidence")
        if "hist_organizationitems" in have and "hist_organizationmembers" in have and "removed_record" in todo:
            live = LIVE.format(**fmt) if "delete_action" in have and "delete_set" in have else NO_LIVE
            # only the columns used below (#347: with every column, the evidence too, this took 41-84 s a build)
            lbcols = ", ".join(["item_id", "checked_at", "passed", "found", "item_owner"]
                               + [x for x in ("owner_substituted", "lifeboat_owner") if x in lb])
            c.execute(REMOVED.format(live=live, hold=LIFEBOAT_HOLD_DAYS, lbcols=lbcols,
                                     sub="CASE WHEN g.kind = 'item' THEN COALESCE(lb.owner_substituted, false) ELSE false END"
                                         if "owner_substituted" in lb else "false",
                                     lbo="lb.lifeboat_owner" if "lifeboat_owner" in lb else "NULL::text", **fmt))
            built.append("removed_record")
    if "agol_entraid_status" in have and "dash_account" in have and {"entra_membership", "entra_group"} & todo:
        snaps = SNAPS_NOW.format(**fmt) + (SNAPS_HIST.format(**fmt) if "hist_entraid_status" in have else "")
        c.execute(MEMBERSHIP.format(snaps=snaps, **fmt))
        current = ", ".join(f"({lit(gid)}, {lit(name)})" for name, gid in current_groups) or "(NULL::text, NULL::text)"
        c.execute(GROUP.format(names=NAMES.format(**fmt) if "hist_entragroupnames" in have else NO_NAMES, current=current, **fmt))
        built += ["entra_membership", "entra_group"]
    if "snap_memberstatus" in have:
        if "status_changes" in todo:
            c.execute(STATUS_CHANGES.format(**fmt))
            built.append("status_changes")
        if "dir_found" in have["snap_memberstatus"] and "student_changes" in todo:
            c.execute(STUDENT_CHANGES.format(**fmt))
            built.append("student_changes")
    counts = {t: c.execute(f"SELECT COUNT(*) FROM {B}.{t}").fetchone()[0] for t in built}
    # indexes the pages join on, and statistics, before the swap (kubernetes-config#347)
    for t, cols in SITE_INDEXES.items():
        if t in built:
            for i, col in enumerate(cols):
                c.execute(f"CREATE INDEX {t}_ix{i} ON {B}.{t} ({col})")
    for t in built:
        c.execute(f"ANALYZE {B}.{t}")
    with c.transaction():
        if whole:
            c.execute(f"DROP SCHEMA IF EXISTS {site} CASCADE")
            c.execute(f"ALTER SCHEMA {B} RENAME TO {site}")
        else:   # only these, one by one in the same transaction; the others stay as they are
            for t in built:
                c.execute(f"DROP TABLE IF EXISTS {site}.{t}")
                c.execute(f"ALTER TABLE {B}.{t} SET SCHEMA {site}")
            c.execute(f"DROP SCHEMA {B} CASCADE")
        c.execute(f"CREATE TABLE IF NOT EXISTS {J}._pg_sync_log (logged_at timestamptz, source text, table_name text, rows bigint, "
                  "seconds double precision, outcome text, code_version text)")
        c.execute(f"INSERT INTO {J}._pg_sync_log VALUES (now(), 'site', %s, %s, %s, 'built', %s)",
                  (", ".join(built), sum(counts.values()), round(time.time() - t0, 2), os.environ.get("AGOL_CODE_VERSION", "")))
    if not quiet:
        print(f"  postgres site tables{'' if whole else ' (from what changed)'}: {', '.join(f'{t} {n:,}' for t, n in counts.items())}; "
              f"{time.time() - t0:.1f} s", flush=True)
    return counts


def main():
    if not agol_pg.configured():
        raise SystemExit("PGHOST, PGDATABASE, PGUSER and PGPASSWORD must be set; nothing was built")
    import agol_db as db
    try:
        with db.connect(read_only=True) as con:
            current = db.current_groups(con)
    except Exception as e:   # the job database busy or missing: the groups' current flag waits for the next build
        print(f"  (the reviewed current groups could not be read: {str(e)[:160]}; built without them)")
        current = []
    with agol_pg.connect("agol site tables") as c:
        build(c, current)
    return 0


if __name__ == "__main__":
    sys.exit(main())
