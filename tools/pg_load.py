"""Copies every table of the job database (DuckDB) into the cluster's PostgreSQL: phase 1 of the move to one database
that every run writes into and the site reads as rows are saved (kubernetes-config#289; Dan, 8 December 2026, 6A).

Why: DuckDB lets one process write a database file and no other process read it meanwhile, so the site sees a run only
after it publishes a copy at its end. PostgreSQL takes many writers and readers at once. This first phase loads
today's tables once (and again whenever it is run), so the later phases can move each writer and each page across
while the DuckDB files stay the record until both agree.

What it does: opens the DuckDB file read-only; for each table, drops the table of the same name in Postgres and
creates it again from the DuckDB rows (DuckDB's postgres extension, one statement per table); then counts the rows on
both sides. Types Postgres has no equivalent for are converted (cast_for_postgres). Records each load in
_pg_load_runs. Exits 1 if any table failed or its counts differ.

Reads nothing from and writes nothing to ArcGIS Online. Connection: the libpq variables PGHOST, PGPORT, PGDATABASE,
PGUSER and PGPASSWORD (the cluster's Secret agol-pg-jobs; kubernetes-config 22-postgres-load.ps1).

    python tools/pg_load.py                     every table of $AGOL_DUCKDB
    python tools/pg_load.py --db other.duckdb --only DASH_Item --only AGOL_ItemDeps
"""
import argparse
import datetime
import os
import re
import sys
import time

import duckdb

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import agol_db as db  # noqa: E402

# Where the image keeps DuckDB's postgres extension (installed at build time: the cluster does not download it)
EXTENSIONS = os.environ.get("DUCKDB_EXTENSION_DIRECTORY")

# DuckDB types Postgres has no column type for, and what they become
_SIMPLE = {"HUGEINT": "DECIMAL(38,0)", "UHUGEINT": "DECIMAL(38,0)", "UBIGINT": "DECIMAL(20,0)", "UINTEGER": "BIGINT",
           "USMALLINT": "INTEGER", "UTINYINT": "SMALLINT", "TINYINT": "SMALLINT", "TIMESTAMP_NS": "TIMESTAMP",
           "TIMESTAMP_MS": "TIMESTAMP", "TIMESTAMP_S": "TIMESTAMP", "BIT": "VARCHAR"}


def q(name):
    return '"' + name.replace('"', '""') + '"'


def cast_for_postgres(column, duck_type):
    """The select expression for one column: as it is, or converted to a type Postgres has. Nested values (STRUCT, MAP,
    UNION, lists of them) become JSON text; ENUM becomes text; unsigned and 128-bit integers become numbers wide
    enough; nanosecond timestamps lose what Postgres cannot hold."""
    t = duck_type.upper()
    col = q(column)
    if t.startswith(("STRUCT", "MAP", "UNION")) or (t.endswith("[]") and t.startswith(("STRUCT", "MAP", "UNION"))) \
            or re.search(r"\b(STRUCT|MAP|UNION)\(", t) or t == "JSON":
        return f"CAST(to_json({col}) AS VARCHAR) AS {col}"
    if t.startswith("ENUM"):
        return f"CAST({col} AS VARCHAR) AS {col}"
    if t in _SIMPLE:
        return f"CAST({col} AS {_SIMPLE[t]}) AS {col}"
    if t.endswith("[]") and t[:-2] in _SIMPLE:
        return f"CAST({col} AS {_SIMPLE[t[:-2]]}[]) AS {col}"
    return col


def tables(con):
    return [r[0] for r in con.execute("SELECT table_name FROM information_schema.tables WHERE table_schema = 'main' "
                                      "AND table_type = 'BASE TABLE' ORDER BY 1").fetchall()]


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--db", default=None, help="the DuckDB file (default: the job database, $AGOL_DUCKDB)")
    ap.add_argument("--only", action="append", help="only this table (repeatable)")
    args = ap.parse_args(argv)
    missing = [v for v in ("PGHOST", "PGDATABASE", "PGUSER", "PGPASSWORD") if not os.environ.get(v)]
    if missing:
        raise SystemExit(f"{', '.join(missing)} not set; nothing was loaded")

    con = db.connect(read_only=True, path=args.db)
    if EXTENSIONS:
        con.execute(f"SET extension_directory = '{EXTENSIONS}'")
    con.execute("LOAD postgres")
    con.execute("ATTACH '' AS pg (TYPE postgres)")   # libpq reads PGHOST, PGDATABASE, PGUSER, PGPASSWORD
    names = [t for t in tables(con) if not args.only or t in args.only]
    started = datetime.datetime.now()
    print(f"{len(names)} tables from {args.db or os.environ.get('AGOL_DUCKDB') or 'the job database'} "
          f"to postgres {os.environ['PGHOST']}/{os.environ['PGDATABASE']}", flush=True)
    failed, rows_total = [], 0
    for name in names:
        t0 = time.time()
        try:
            cols = con.execute(f"SELECT column_name, data_type FROM information_schema.columns WHERE table_schema = 'main' "
                               f"AND table_name = ? ORDER BY ordinal_position", [name]).fetchall()
            select = ", ".join(cast_for_postgres(c, t) for c, t in cols)
            con.execute(f"DROP TABLE IF EXISTS pg.public.{q(name)}")
            con.execute(f"CREATE TABLE pg.public.{q(name)} AS SELECT {select} FROM main.{q(name)}")
            here = con.execute(f"SELECT COUNT(*) FROM main.{q(name)}").fetchone()[0]
            there = con.execute(f"SELECT COUNT(*) FROM pg.public.{q(name)}").fetchone()[0]
            ok = here == there
            rows_total += there
            print(f"  {'ok  ' if ok else 'DIFF'} {name}: {here:,} rows here, {there:,} in postgres, {time.time() - t0:.1f} s", flush=True)
            if not ok:
                failed.append(f"{name} (counts differ: {here} and {there})")
        except Exception as e:   # one table's failure is reported; the others still load
            print(f"  FAIL {name}: {str(e)[:300]}", flush=True)
            failed.append(f"{name} ({str(e)[:120]})")
    con.execute("CREATE TABLE IF NOT EXISTS pg.public._pg_load_runs (started TIMESTAMP, finished TIMESTAMP, source VARCHAR, "
                "tables INTEGER, rows BIGINT, failed VARCHAR, code_version VARCHAR)")
    con.execute("INSERT INTO pg.public._pg_load_runs VALUES (?, ?, ?, ?, ?, ?, ?)",
                [started, datetime.datetime.now(), args.db or os.environ.get("AGOL_DUCKDB") or "", len(names), rows_total,
                 "; ".join(failed), os.environ.get("AGOL_CODE_VERSION", "")])
    print(f"loaded {len(names) - len(failed)} of {len(names)} tables, {rows_total:,} rows, in "
          f"{(datetime.datetime.now() - started).total_seconds() / 60:.1f} min" + (f"; FAILED: {'; '.join(failed)}" if failed else ""), flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
