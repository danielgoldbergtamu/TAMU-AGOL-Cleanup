"""Tests of the copy into Postgres (agol_pg_sync.py, kubernetes-config#289 phase 3, D-0180). Nothing signs in to
ArcGIS Online.

Always (a second DuckDB file standing in for Postgres): a changed table is copied and an unchanged one is not; a changed
value, an added row, a repeated row and an added column each count as a change; a table gone from the writer is dropped;
only= copies just those; every copy is logged; types Postgres lacks are converted. With Postgres (PGHOST etc. set: the
image build's test job): the same against a real Postgres, the swap is seen whole by a reader, and a second schema
(the sweep's) is kept apart.

Run: python tests/test_pg_sync.py
"""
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
    # another writer's schema (the sweep's) is apart: its sync neither sees nor drops the first one's tables
    other = duckdb.connect(os.path.join(tempfile.mkdtemp(), "sweep.duckdb"))
    other.execute("CREATE TABLE c AS SELECT 1 AS k")
    r = ps.sync(other, source="sweep-test", schema="synctest2", quiet=True)
    assert r["copied"] == ["c"] and not r["dropped"] and not r["failed"], r
    assert rows_of("a") == 1002 and rows_of("c", "synctest2") == 1
    left = admin.execute("SELECT COUNT(*) FROM pg_tables WHERE tablename LIKE '%\\_\\_sync'").fetchone()[0]
    assert left == 0, "a temporary table was left behind"
    log = dict(admin.execute("SELECT outcome, COUNT(*) FROM synctest._pg_sync_log GROUP BY 1").fetchall())
    assert log.get("copied", 0) >= 8 and log.get("dropped") == 2 and not any(k.startswith("failed") for k in log), log
    compare_sweep_and_handover(admin)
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
    admin.execute('CREATE TABLE cmp_sweep."SWEEP_HandedOver" (run_id text, handed_at timestamp, file text)')
    admin.execute("""INSERT INTO cmp_sweep."SWEEP_HandedOver" VALUES ('r1', now(), 'f'), ('r2', now(), 'f'), ('r3', now(), 'f')""")
    admin.execute('CREATE TABLE cmp_sweep."LIFEBOAT_Check" (run_id text, item_id text, result text, extra text)')
    admin.execute("""INSERT INTO cmp_sweep."LIFEBOAT_Check" VALUES ('r1','a','ok','x'), ('r1','b','missing','x'),
                     ('r2','c','ok','x'), ('r3','d','ok','x'), ('r9','e','ok','x')""")
    # the job database: r1 the same (it lacks the sweep's newer column "extra", which is left out), r2 differs, r3 not taken in
    admin.execute('CREATE TABLE cmp_job."LIFEBOAT_Check" (run_id text, item_id text, result text, workstation text)')
    admin.execute("""INSERT INTO cmp_job."LIFEBOAT_Check" VALUES ('r1','b','missing','w'), ('r1','a','ok','w'), ('r2','c','failed','w')""")
    out = pcs.compare(admin, sweep="cmp_sweep", job="cmp_job")
    assert len(out) == 1, out
    t, agree, not_yet, differ, which = out[0]
    assert (t, agree, not_yet, differ) == ("LIFEBOAT_Check", 1, 1, 1) and which[0].startswith("r2 "), out
    assert admin.execute("SELECT runs_differ FROM cmp_job._pg_compare").fetchone()[0] == 1
    assert "1 differ" in pcs.report(out)


def main():
    casts()
    stand_in()
    with_postgres()
    print("pg sync: all tests passed")


if __name__ == "__main__":
    main()
