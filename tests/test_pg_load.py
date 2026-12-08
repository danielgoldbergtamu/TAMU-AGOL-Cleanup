"""Tests of the PostgreSQL load (tools/pg_load.py, kubernetes-config#289): every DuckDB column type becomes one
Postgres can hold, and the converted select runs. No Postgres needed; nothing signs in. Run: python tests/test_pg_load.py"""
import os
import sys

import duckdb

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, ROOT)


def main():
    import pg_load as p
    assert p.cast_for_postgres("a", "VARCHAR") == '"a"'
    assert p.cast_for_postgres("n", "HUGEINT") == 'CAST("n" AS DECIMAL(38,0)) AS "n"'
    assert p.cast_for_postgres("s", "STRUCT(x INTEGER)").startswith("CAST(to_json(")
    assert p.cast_for_postgres("l", "STRUCT(x INTEGER)[]").startswith("CAST(to_json(")
    assert p.cast_for_postgres("v", "INTEGER[]") == '"v"'
    assert p.cast_for_postgres('we"ird', "VARCHAR") == '"we""ird"'
    con = duckdb.connect()
    con.execute("CREATE TYPE mood AS ENUM ('a', 'b')")
    con.execute("""CREATE TABLE t AS SELECT 1::HUGEINT AS h, 2::UBIGINT AS ub, 3::UTINYINT AS ut, 'a'::mood AS e,
        {'x': 1} AS s, [{'x': 1}] AS ls, MAP {'k': 1} AS m, [1, 2]::UINTEGER[] AS lu, now()::TIMESTAMP::TIMESTAMP_NS AS tn,
        'text' AS v, [1, 2] AS li""")
    cols = con.execute("SELECT column_name, data_type FROM information_schema.columns WHERE table_name = 't' ORDER BY ordinal_position").fetchall()
    select = ", ".join(p.cast_for_postgres(c, t) for c, t in cols)
    out = dict(zip([c for c, _ in cols], [r[1] for r in con.execute(f"DESCRIBE SELECT {select} FROM t").fetchall()]))
    allowed = ("DECIMAL", "BIGINT", "INTEGER", "SMALLINT", "VARCHAR", "TIMESTAMP", "INTEGER[]", "BIGINT[]")
    assert all(any(v.startswith(a) for a in allowed) for v in out.values()), out
    assert out["s"] == out["ls"] == out["m"] == out["e"] == "VARCHAR" and out["tn"] == "TIMESTAMP", out
    assert con.execute(f"SELECT {select} FROM t").fetchone()   # the converted select runs
    con.close()

    # the load itself, set up as in the cluster: the job database attached read-only, the destination writable. A
    # second DuckDB file stands in for Postgres (8 December 2026: the first load in the cluster opened the job database
    # read-only, DuckDB then attached Postgres read-only too, and every table was refused)
    import tempfile
    tmp = tempfile.mkdtemp()
    src, dst = os.path.join(tmp, "job.duckdb"), os.path.join(tmp, "dest.duckdb")
    c = duckdb.connect(src)
    c.execute("CREATE TABLE a AS SELECT range AS n, 'x' AS v FROM range(1000)")
    c.execute("CREATE TABLE b AS SELECT 1::HUGEINT AS h")
    c.close()
    con = duckdb.connect()
    con.execute(f"ATTACH '{src}' AS src (READ_ONLY)")
    con.execute(f"ATTACH '{dst}' AS pg")
    assert p.tables(con) == ["a", "b"]
    failed, rows = p.load(con, p.tables(con), target="pg.main")
    assert not failed and rows == 1001, (failed, rows)
    failed, rows = p.load(con, ["a"], target="pg.main")   # again: replaced, not added to
    assert not failed and rows == 1000 and con.execute("SELECT COUNT(*) FROM pg.main.a").fetchone()[0] == 1000
    try:
        con.execute("CREATE TABLE src.main.z (i INTEGER)")
        raise AssertionError("the job database was writable")
    except duckdb.Error:
        pass
    print("pg load: all tests passed")


if __name__ == "__main__":
    main()
