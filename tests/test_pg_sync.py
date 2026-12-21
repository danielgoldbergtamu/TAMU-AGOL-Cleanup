"""Tests of the copy into Postgres (agol_pg_sync.py, kubernetes-config#289 phase 3, D-0180). Nothing signs in to
ArcGIS Online.

Always (a second DuckDB file standing in for Postgres): a changed table is copied and an unchanged one is not; a changed
value, an added row, a repeated row and an added column each count as a change; a table gone from the writer is dropped;
only= copies just those; every copy is logged; types Postgres lacks are converted. With Postgres (PGHOST etc. set: the
image build's test job): the same against a real Postgres, the swap is seen whole by a reader, and a second schema
(the sweep's) is kept apart.

Run: python tests/test_pg_sync.py
"""
import datetime
import os
import sys
import tempfile

import duckdb

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import agol_pg_sync as ps  # noqa: E402


def casts():
    assert ps.cast_for_postgres("a", "VARCHAR") == '"a"'
    assert ps.cast_for_postgres("n", "HUGEINT") == 'CAST("n" AS DECIMAL(38,0)) AS "n"'
    assert ps.cast_for_postgres("s", "STRUCT(x INTEGER)").startswith("CAST(to_json(")
    assert ps.cast_for_postgres("l", "STRUCT(x INTEGER)[]").startswith("CAST(to_json(")
    assert ps.cast_for_postgres("v", "INTEGER[]") == '"v"'
    assert ps.cast_for_postgres('we"ird', "VARCHAR") == '"we""ird"'
    assert len(ps.temp_name("x" * 60)) <= 63 and ps.temp_name("a") == "a__sync"


def scenario(con, target, schema, rows_of):
    """The same steps against a stand-in or a real Postgres. rows_of(name) counts a copied table's rows there."""
    con.execute("CREATE OR REPLACE TABLE a AS SELECT range AS i, 'x' || range AS t FROM range(1000)")
    con.execute("CREATE OR REPLACE TABLE b (id INTEGER, h HUGEINT, s STRUCT(x INTEGER))")
    con.execute("INSERT INTO b VALUES (1, 2, {'x': 3})")
    con.execute('CREATE OR REPLACE TABLE "we ird-#" (v VARCHAR)')
    con.execute("""INSERT INTO "we ird-#" VALUES ('it''s')""")
    kw = dict(target=target, schema=schema, quiet=True)
    r = ps.sync(con, **kw)
    assert not r["failed"] and sorted(r["copied"]) == ["a", "b", "we ird-#"], r
    assert rows_of("a") == 1000 and rows_of("we ird-#") == 1
    r = ps.sync(con, **kw)
    assert r["copied"] == [] and r["same"] == 3 and not r["failed"], r          # nothing changed: nothing copied
    con.execute("UPDATE a SET t = 'y' WHERE i = 5")
    assert ps.sync(con, **kw)["copied"] == ["a"]                               # a changed value
    con.execute("INSERT INTO a SELECT * FROM a WHERE i = 7")
    assert ps.sync(con, **kw)["copied"] == ["a"] and rows_of("a") == 1001      # a repeated row
    con.execute("ALTER TABLE b ADD COLUMN extra VARCHAR")
    assert ps.sync(con, **kw)["copied"] == ["b"]                               # an added column
    con.execute("INSERT INTO a VALUES (5000, 'z')")
    con.execute("INSERT INTO b VALUES (9, 9, {'x': 9}, 'e')")
    r = ps.sync(con, only=["a"], **kw)
    assert r["copied"] == ["a"] and not r["dropped"], r                        # only=: b waits for the next sync
    assert ps.sync(con, **kw)["copied"] == ["b"]
    con.execute("DROP TABLE b")
    r = ps.sync(con, **kw)
    assert r["dropped"] == ["b"] and not r["failed"], r
    r = ps.sync(con, force=True, **kw)
    assert sorted(r["copied"]) == ["a", "we ird-#"], r                         # force: all, changed or not
    r = ps.sync(con, exclude=("a",), **kw)
    assert r["dropped"] == ["a"] and r["copied"] == [] and rows_of("we ird-#") == 1, r   # excluded: dropped there
    r = ps.sync(con, exclude=("a",), **kw)
    assert r["dropped"] == [] and r["copied"] == [] and r["same"] == 1, r      # and not copied again
    assert ps.sync(con, **kw)["copied"] == ["a"]                               # included again: copied


def stand_in():
    tmp = tempfile.mkdtemp()
    con = duckdb.connect(os.path.join(tmp, "writer.duckdb"))
    con.execute(f"ATTACH '{os.path.join(tmp, 'standin.duckdb')}' AS standin")
    scenario(con, "standin", "main", lambda n: con.execute(f"SELECT COUNT(*) FROM standin.main.{ps.q(n)}").fetchone()[0])
    assert not ps.tables(con, "standin").count("a__sync")                      # no temporary table left behind
    log = con.execute("SELECT outcome, COUNT(*) FROM standin.main._pg_sync_log GROUP BY 1 ORDER BY 1").fetchall()
    assert dict(log)["copied"] >= 8 and dict(log)["dropped"] == 2, log
    # the copy of a read-only database (tools/pg_load.py): attached under another name, read from with catalog=
    con.close()
    ro = duckdb.connect()
    ro.execute(f"ATTACH '{os.path.join(tmp, 'writer.duckdb')}' AS src (READ_ONLY)")
    ro.execute(f"ATTACH '{os.path.join(tmp, 'standin2.duckdb')}' AS standin2")
    r = ps.sync(ro, catalog="src", target="standin2", schema="main", quiet=True)
    assert sorted(r["copied"]) == ["a", "we ird-#"] and not r["failed"], r


def with_postgres():
    if not all(os.environ.get(v) for v in ("PGHOST", "PGDATABASE", "PGUSER", "PGPASSWORD")):
        print("  (Postgres part skipped: PGHOST etc. not set)")
        return
    import psycopg
    admin = psycopg.connect("", autocommit=True)
    for s in ("synctest", "synctest2"):
        admin.execute(f"DROP SCHEMA IF EXISTS {s} CASCADE")
    con = duckdb.connect(os.path.join(tempfile.mkdtemp(), "writer.duckdb"))

    def rows_of(n, schema="synctest"):
        return admin.execute(f'SELECT COUNT(*) FROM {schema}."{n.replace(chr(34), chr(34) * 2)}"').fetchone()[0]
    scenario(con, "pg", "synctest", rows_of)
    assert rows_of("a") == 1002
    con.execute('CREATE TABLE "Mixed_Case" ("Item ID" VARCHAR, "Title" VARCHAR, n HUGEINT)')
    con.execute("INSERT INTO \"Mixed_Case\" VALUES ('x', 'y', 1)")
    assert ps.sync(con, schema="synctest", quiet=True)["copied"] == ["Mixed_Case"]
    assert admin.execute('SELECT "item id", title, n FROM synctest.mixed_case').fetchone() == ("x", "y", 1)
    con.execute("DROP TABLE \"Mixed_Case\"")
    assert ps.sync(con, schema="synctest", quiet=True)["dropped"] == ["Mixed_Case"]
    assert not admin.execute("SELECT 1 FROM pg_tables WHERE schemaname = 'synctest' AND tablename = 'mixed_case'").fetchone()
    # the listed indexes are on the table once it is swapped in (#347), and a listed column a table lacks skips only that
    con.execute("CREATE TABLE LIFEBOAT_Check AS SELECT 'i' || range AS item_id, TIMESTAMP '2026-12-01' + INTERVAL (range) MINUTE AS checked_at FROM range(50)")
    con.execute("CREATE TABLE dash_item AS SELECT 'i1' AS item_id")   # no key column: that index is skipped
    r = ps.sync(con, schema="synctest", quiet=True)
    assert sorted(r["copied"]) == ["LIFEBOAT_Check", "dash_item"] and not r["failed"], r
    ix = {d for (d,) in admin.execute("SELECT indexdef FROM pg_indexes WHERE schemaname = 'synctest' AND tablename = 'lifeboat_check'").fetchall()}
    assert len(ix) == 1 and "(item_id, checked_at DESC)" in next(iter(ix)), ix
    ix = [d for (d,) in admin.execute("SELECT indexdef FROM pg_indexes WHERE schemaname = 'synctest' AND tablename = 'dash_item'").fetchall()]
    assert len(ix) == 1 and "(item_id)" in ix[0], ix
    assert admin.execute("SELECT reltuples FROM pg_class WHERE oid = 'synctest.lifeboat_check'::regclass").fetchone()[0] == 50   # analyzed
    con.execute("UPDATE LIFEBOAT_Check SET checked_at = checked_at + INTERVAL 1 DAY")
    assert ps.sync(con, schema="synctest", quiet=True)["copied"] == ["LIFEBOAT_Check"]   # copied again: index names do not clash
    con.execute("DROP TABLE LIFEBOAT_Check")
    con.execute("DROP TABLE dash_item")
    assert sorted(ps.sync(con, schema="synctest", quiet=True)["dropped"]) == ["LIFEBOAT_Check", "dash_item"]
    # another writer's schema (the sweep's) is apart: its sync neither sees nor drops the first one's tables
    other = duckdb.connect(os.path.join(tempfile.mkdtemp(), "sweep.duckdb"))
    other.execute("CREATE TABLE c AS SELECT 1 AS k")
    r = ps.sync(other, source="sweep-test", schema="synctest2", quiet=True)
    assert r["copied"] == ["c"] and not r["dropped"] and not r["failed"], r
    assert rows_of("a") == 1002 and rows_of("c", "synctest2") == 1
    left = admin.execute("SELECT COUNT(*) FROM pg_tables WHERE tablename LIKE '%\\_\\_sync'").fetchone()[0]
    assert left == 0, "a temporary table was left behind"
    log = dict(admin.execute("SELECT outcome, COUNT(*) FROM synctest._pg_sync_log GROUP BY 1").fetchall())
    assert log.get("copied", 0) >= 8 and log.get("dropped") == 5 and not any(k.startswith("failed") for k in log), log
    compare_sweep_and_handover(admin)
    site_tables(admin)
    # Postgres not answering: the writer is told nothing and carries on
    os.environ["PGPORT"] = "1"
    r = ps.sync(con, schema="synctest", quiet=True)
    assert r["failed"] and not r["copied"], r
    os.environ.pop("PGPORT")
    print("  Postgres part passed")


def compare_sweep_and_handover(admin):
    """tools/pg_compare_sweep.py: run by run, the sweep's rows against the job database's."""
    sys.path.insert(0, os.path.join(ROOT, "tools"))
    import pg_compare_sweep as pcs
    for s in ("cmp_sweep", "cmp_job"):
        admin.execute(f"DROP SCHEMA IF EXISTS {s} CASCADE")
        admin.execute(f"CREATE SCHEMA {s}")
    admin.execute('CREATE TABLE cmp_sweep.sweep_handedover (run_id text, handed_at timestamp, file text)')
    admin.execute("""INSERT INTO cmp_sweep.sweep_handedover VALUES ('r1', now(), 'f'), ('r2', now(), 'f'), ('r3', now(), 'f')""")
    admin.execute('CREATE TABLE cmp_sweep.lifeboat_check (run_id text, item_id text, result text, extra text)')
    admin.execute("""INSERT INTO cmp_sweep.lifeboat_check VALUES ('r1','a','ok','x'), ('r1','b','missing','x'),
                     ('r2','c','ok','x'), ('r3','d','ok','x'), ('r9','e','ok','x')""")
    # the job database: r1 the same (it lacks the sweep's newer column "extra", which is left out), r2 differs, r3 not taken in
    admin.execute('CREATE TABLE cmp_job.lifeboat_check (run_id text, item_id text, result text, workstation text)')
    admin.execute("""INSERT INTO cmp_job.lifeboat_check VALUES ('r1','b','missing','w'), ('r1','a','ok','w'), ('r2','c','failed','w')""")
    out = pcs.compare(admin, sweep="cmp_sweep", job="cmp_job")
    assert len(out) == 1, out
    t, agree, not_yet, differ, which = out[0]
    assert (t, agree, not_yet, differ) == ("lifeboat_check", 1, 1, 1) and which[0].startswith("r2 "), out
    assert admin.execute("SELECT runs_differ FROM cmp_job._pg_compare").fetchone()[0] == 1
    assert "1 differ" in pcs.report(out)
    # the deletion ledger (phase 5): set by set, the workstation's copy (schema ledger) against the hand-over's
    admin.execute("DROP SCHEMA IF EXISTS cmp_ledger CASCADE")
    admin.execute("CREATE SCHEMA cmp_ledger")
    admin.execute("CREATE TABLE cmp_ledger.delete_set (set_id text, reason_code text)")
    admin.execute("INSERT INTO cmp_ledger.delete_set VALUES ('s1', 'test-delete'), ('s2', 'other')")
    admin.execute("CREATE TABLE cmp_ledger.delete_action (set_id text, run_id text, target_id text, result text)")
    admin.execute("INSERT INTO cmp_ledger.delete_action VALUES ('s1', 'x', 'a', 'deleted'), ('s2', 'y', 'b', 'would delete'), "
                  "('s3', 'z', 'c', 'restored'), ('s3', 'w', 'c', 'passed')")
    admin.execute("CREATE TABLE cmp_job.delete_set (set_id text, reason_code text)")
    admin.execute("INSERT INTO cmp_job.delete_set VALUES ('s1', 'test-delete')")
    admin.execute("CREATE TABLE cmp_job.delete_action (set_id text, run_id text, target_id text, result text)")
    admin.execute("INSERT INTO cmp_job.delete_action VALUES ('s1', 'x', 'a', 'skipped'), ('s3', 'z', 'c', 'restored')")
    admin.execute("INSERT INTO cmp_ledger.delete_set VALUES ('s3', 'test-delete')")
    led = pcs.compare_ledger(admin, ledger="cmp_ledger", job="cmp_job")
    got = {t: (a, n, d) for t, a, n, d, _ in led}
    # s1 agrees in delete_set and differs in delete_action; s2 is not taken in yet in either; s3's delete_action is
    # only partly handed over (the job database's one row is in the ledger too): not taken in yet, not a difference
    assert got == {"ledger.delete_set": (1, 2, 0), "ledger.delete_action": (0, 2, 1)}, got
    assert pcs.compare_ledger(admin, ledger="no_such_schema", job="cmp_job") == []


def site_tables(admin):
    """tools/pg_site_tables.py: the site's own tables, worked out in Postgres from small job tables."""
    sys.path.insert(0, os.path.join(ROOT, "tools"))
    import pg_site_tables as st
    for s in ("sj", "st", "st_build"):
        admin.execute(f"DROP SCHEMA IF EXISTS {s} CASCADE")
    admin.execute("CREATE SCHEMA sj")
    for sql in [
        "CREATE TABLE sj.lifeboat_check (item_id text, run_id text, checked_at timestamp, passed boolean, found boolean, item_owner text, "
        "backup_year integer, owner_substituted boolean, lifeboat_owner text, evidence text, agol_url text, lifeboat_url text, evidence_sha256 text)",
        "INSERT INTO sj.lifeboat_check VALUES ('i1','r1','2026-12-01',false,true,'Ann','2014',false,NULL,'e-old','u','l','h'), "
        "('i1','r2','2026-12-05',true,true,'Ann',2014,false,NULL,'e-new','u','l','h'), ('i2','r2','2026-12-05',false,false,'bob',2014,false,NULL,NULL,'u','l','h'), "
        "('i3','r2','2026-12-05',true,true,'gone',2015,true,'other',NULL,'u','l','h')",
        "CREATE TABLE sj.lifeboat_restoredyears (year integer, restored_on text, said_by text, exported_at timestamp)",
        "INSERT INTO sj.lifeboat_restoredyears VALUES (2014, 'x', 'y', now())",
        'CREATE TABLE sj.hist_organizationitems ("item id" text, title text, "item type" text, owner text, last_seen date, '
        '"feature storage size" double precision, "file storage size" double precision)',
        "INSERT INTO sj.hist_organizationitems VALUES ('i1','old title','Map','ann','2026-12-01',1024,0), ('i1','new title','Map','ann','2026-12-04',2048,0), "
        "('i9','kept','Map','ann','2026-12-07',0,0), ('i3','three','Map','gone','2026-12-04',0,0)",
        "CREATE TABLE sj.hist_organizationmembers (username text, last_seen date)",
        "INSERT INTO sj.hist_organizationmembers VALUES ('Ann','2026-12-07'), ('Gone','2026-12-04')",
        "CREATE TABLE sj.delete_set (set_id text, reason_code text, reason_text text)",
        "INSERT INTO sj.delete_set VALUES ('s1','status2','left the university')",
        "CREATE TABLE sj.delete_action (set_id text, target_id text, phase text, result text, acted_at timestamp)",
        "INSERT INTO sj.delete_action VALUES ('s1','i1','live','done','2026-12-05 10:00')",
        "CREATE TABLE sj.agol_entraid_status (username text, groups text, updated_date timestamp)",
        "INSERT INTO sj.agol_entraid_status VALUES ('Ann','G1, g2',  '2026-12-07'), ('bob','', '2026-12-07')",
        "CREATE TABLE sj.hist_entraid_status (username text, groups text, first_seen date, last_seen date)",
        "INSERT INTO sj.hist_entraid_status VALUES ('ann','g1,g3','2026-11-01','2026-11-30')",
        "CREATE TABLE sj.hist_entragroupnames (groupid text, name text, firstseen date, lastseen date)",
        "INSERT INTO sj.hist_entragroupnames VALUES ('G1','Old name','2026-01-01','2026-06-01'), ('G1','Group one','2026-06-02','2026-12-07')",
        "CREATE TABLE sj.dash_account (key text, classification text)",
        "INSERT INTO sj.dash_account VALUES ('ann','current')",
        "CREATE TABLE sj.snap_memberstatus (username text, as_of date, run_id text, classification text, unit text, projected_status integer, "
        "feature_gb double precision, items integer, dir_found text, dir_classification text, dir_affiliation text, dir_major text, "
        "dir_college text, dir_department text, dir_degree_awarded text, entra_status text, entra_department text)",
        "INSERT INTO sj.snap_memberstatus VALUES "
        "('ann','2026-12-01','20261201-0630','student','A',1,1,1,'found','U2','student','GEOG','GEO','Geog',NULL,'ok','d'), "
        "('ann','2026-12-02','20261202-0630','departed','A',2,1,1,'found','','alumni','GEOG','GEO','Geog','BS','gone','d')",
    ]:
        admin.execute(sql)
    counts = st.build(admin, [("Group one (current)", "g1")], job="sj", site="st", quiet=True)
    assert counts == {"lifeboat_latest": 3, "lifeboat_evidence": 1, "removed_record": 3, "entra_membership": 3,
                      "entra_group": 3, "status_changes": 1, "student_changes": 1}, counts
    assert admin.execute("SELECT state FROM st.lifeboat_latest WHERE item_id = 'i1'").fetchone()[0] == "confirmed"
    assert admin.execute("SELECT evidence FROM st.lifeboat_evidence").fetchone()[0] == "e-new"   # newest, restored year only
    r = {x[0]: x[1:] for x in admin.execute(
        "SELECT id, title, reason_code, removed_by, lifeboat_state, feature_gb, lifeboat_release_on FROM st.removed_record").fetchall()}
    assert r["i1"][:4] == ("new title", "status2", datetime.date(2026, 12, 5), "confirmed") and r["i1"][4] == 2.0, r
    assert r["i1"][5] == datetime.date(2026, 12, 5) + datetime.timedelta(days=180)
    assert r["i3"][1] == "removed outside the cleanup" and r["i3"][2] == datetime.date(2026, 12, 7), r
    assert r["gone"][3] == "1 items in the Lifeboat", r
    m = {(k, g): (h, str(f), str(l_)) for k, g, h, f, l_ in admin.execute(
        "SELECT key, group_id, held_now, first_seen, last_seen FROM st.entra_membership").fetchall()}
    assert m == {("ann", "g1"): (True, "2026-11-01", "2026-12-07"), ("ann", "g2"): (True, "2026-12-07", "2026-12-07"),
                 ("ann", "g3"): (False, "2026-11-01", "2026-11-30")}, m
    g = {x[0]: x[1:] for x in admin.execute("SELECT group_id, name, current_group, members_now, current_now, lost FROM st.entra_group").fetchall()}
    assert g["g1"] == ("Group one", True, 1, 1, 0) and g["g3"] == (None, False, 0, 0, 1), g
    assert admin.execute("SELECT prev_classification, classification FROM st.status_changes").fetchone() == ("student", "departed")
    assert admin.execute("SELECT prev_dir_classification, entra_status FROM st.student_changes").fetchone() == ("U2", "gone")
    assert not admin.execute("SELECT 1 FROM information_schema.schemata WHERE schema_name = 'st_build'").fetchone()
    ix = {t for (t,) in admin.execute("SELECT tablename FROM pg_indexes WHERE schemaname = 'st'").fetchall()}
    assert {"lifeboat_latest", "lifeboat_evidence", "entra_membership"} <= ix, ix   # #347
    st.build(admin, [], job="sj", site="st", quiet=True)   # again: replaced whole
    assert admin.execute("SELECT COUNT(*) FROM st.entra_group WHERE current_group").fetchone()[0] == 0
    # kubernetes-config#360: only the site tables built from what changed, the others kept as they are
    admin.execute("INSERT INTO sj.snap_memberstatus SELECT username, '2026-12-03', '20261203-0630', 'current', unit, 0, feature_gb, "
                  "items, dir_found, dir_classification, dir_affiliation, dir_major, dir_college, dir_department, dir_degree_awarded, "
                  "entra_status, entra_department FROM sj.snap_memberstatus WHERE run_id = '20261202-0630'")
    admin.execute("DELETE FROM sj.dash_account")   # would empty entra_group if it were built again
    before = admin.execute("SELECT COUNT(*) FROM st.entra_group").fetchone()[0]
    assert st.build(admin, [], job="sj", site="st", quiet=True, changed=["SOMETHING_ELSE"]) == {}
    counts = st.build(admin, [], job="sj", site="st", quiet=True, changed=["SNAP_MemberStatus"])
    assert set(counts) == {"status_changes", "student_changes"}, counts
    assert admin.execute("SELECT COUNT(*) FROM st.status_changes").fetchone()[0] == 2   # built again: the new change
    assert admin.execute("SELECT COUNT(*) FROM st.entra_group").fetchone()[0] == before   # kept
    assert admin.execute("SELECT COUNT(*) FROM st.lifeboat_latest").fetchone()[0] == 3   # kept, with its index
    assert "lifeboat_latest" in {t for (t,) in admin.execute("SELECT tablename FROM pg_indexes WHERE schemaname = 'st'").fetchall()}
    assert not admin.execute("SELECT 1 FROM information_schema.schemata WHERE schema_name = 'st_build'").fetchone()


def main():
    casts()
    stand_in()
    with_postgres()
    print("pg sync: all tests passed")


if __name__ == "__main__":
    main()
