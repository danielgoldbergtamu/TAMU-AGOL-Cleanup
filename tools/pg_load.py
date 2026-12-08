"""Copies every table of the job database (DuckDB) into the cluster's PostgreSQL, changed or not: phase 1 of the move
to one database (kubernetes-config#289; Dan, 8 December 2026, 6A), and since phase 3 the way to copy everything again
by hand (22-postgres-load.ps1). The copy itself is agol_pg_sync.sync (force=True): each table written under a
temporary name and swapped in whole, with its row count checked and its fingerprint recorded, so the copies made after
each step (phase 3) then copy only what changed. Records each load in _pg_load_runs. Exits 1 if any table failed.

Reads nothing from and writes nothing to ArcGIS Online. Connection: the libpq variables PGHOST, PGPORT, PGDATABASE,
PGUSER and PGPASSWORD (the cluster's Secret agol-pg-jobs).

    python tools/pg_load.py                     every table of $AGOL_DUCKDB
    python tools/pg_load.py --db other.duckdb --only DASH_Item --only AGOL_ItemDeps
"""
import argparse
import datetime
import os
import sys

import duckdb

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import agol_db as db  # noqa: E402
import agol_pg_sync  # noqa: E402
sys.path.insert(0, os.path.join(ROOT, "tools"))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--db", default=None, help="the DuckDB file (default: the job database, $AGOL_DUCKDB)")
    ap.add_argument("--only", action="append", help="only this table (repeatable)")
    args = ap.parse_args(argv)
    missing = [v for v in ("PGHOST", "PGDATABASE", "PGUSER", "PGPASSWORD") if not os.environ.get(v)]
    if missing:
        raise SystemExit(f"{', '.join(missing)} not set; nothing was loaded")
    source = args.db or db.db_path()
    con = duckdb.connect()   # in memory: the job database read-only, Postgres writable, each attached on its own
    con.execute(f"ATTACH {agol_pg_sync.lit(source)} AS src (READ_ONLY)")
    started = datetime.datetime.now()
    print(f"every table of {source} to postgres {os.environ['PGHOST']}/{os.environ['PGDATABASE']}", flush=True)
    r = agol_pg_sync.sync(con, catalog="src", only=args.only, force=True, quiet=True)
    n = len(r["copied"]) + len(r["failed"])
    agol_pg_sync.attach(con)
    con.execute("CREATE TABLE IF NOT EXISTS pg.public._pg_load_runs (started TIMESTAMP, finished TIMESTAMP, source VARCHAR, "
                "tables INTEGER, rows BIGINT, failed VARCHAR, code_version VARCHAR)")
    con.execute("INSERT INTO pg.public._pg_load_runs VALUES (?, ?, ?, ?, ?, ?, ?)",
                [started, datetime.datetime.now(), source, n, None, "; ".join(r["failed"]), os.environ.get("AGOL_CODE_VERSION", "")])
    print(f"loaded {len(r['copied'])} of {n} tables in {r['seconds'] / 60:.1f} min"
          + (f"; dropped (gone from the job database): {', '.join(r['dropped'])}" if r["dropped"] else "")
          + (f"; FAILED: {'; '.join(r['failed'])}" if r["failed"] else ""), flush=True)
    import agol_pg
    import pg_site_tables
    con.execute("DETACH src")   # one process may not hold the same file twice
    try:   # the site's own tables, worked out from what was loaded (phase 4)
        with db.connect(read_only=True) as jc:
            current = db.current_groups(jc)
    except Exception as e:
        print(f"  (the reviewed current groups could not be read: {str(e)[:160]})")
        current = []
    with agol_pg.connect("agol site tables") as c:
        pg_site_tables.build(c, current)
    return 1 if r["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
