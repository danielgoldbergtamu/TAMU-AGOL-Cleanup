"""Copies the tables a DuckDB writer changed into the cluster's PostgreSQL: phase 3 of the move to one database
(kubernetes-config#289; Dan, 8 December 2026, D-0180: "1a then I want to get us to 1c eventually").

Why: about 70 places in 16 files write to the job database in DuckDB SQL. Rather than rewrite them now (that is 1C, the
end state), every writer keeps DuckDB, and after each daily step, every few minutes of the item dependencies run and
after every sweep batch, sync() copies each table whose contents changed into Postgres. Both databases are then
written, so they can be compared for a week before DuckDB is retired (phase 6).

How a table is copied: its fingerprint (row count, a sum of every row's hash, and its columns and types) is compared
with the one recorded at its last copy (_pg_sync). If it differs, the table is written to Postgres under a temporary
name, then swapped in for the old one in one transaction, with its new fingerprint: a reader sees the old table or the
new, never half of one. A table gone from DuckDB is dropped from Postgres too. Every copy is logged (_pg_sync_log:
which, how many rows, how long, or why it failed: timings for the write-up, D-0178).

Never fails the writer: DuckDB stays the record until phase 6. A failure is printed, logged where it can be, and the
table is copied at the next sync. Does nothing where Postgres is not configured (the PG* variables; agol_pg).

Reads nothing from and writes nothing to ArcGIS Online.
"""
import hashlib
import os
import re
import time

import agol_pg

# part of every recorded fingerprint: a new format makes the next sync copy every table once (v2: lower case names in
# Postgres, 8 December 2026; v3: indexes, 21 December 2026, so every table gets its INDEXES at the next sync, #347)
FORMAT = "v3"
# DuckDB types Postgres has no column type for, and what they become
_SIMPLE = {"HUGEINT": "DECIMAL(38,0)", "UHUGEINT": "DECIMAL(38,0)", "UBIGINT": "DECIMAL(20,0)", "UINTEGER": "BIGINT",
           "USMALLINT": "INTEGER", "UTINYINT": "SMALLINT", "TINYINT": "SMALLINT", "TIMESTAMP_NS": "TIMESTAMP",
           "TIMESTAMP_MS": "TIMESTAMP", "TIMESTAMP_S": "TIMESTAMP", "BIT": "VARCHAR"}
LOG = ("CREATE TABLE IF NOT EXISTS {s}._pg_sync_log (logged_at timestamptz, source text, table_name text, rows bigint, "
       "seconds double precision, outcome text, code_version text)")
STATE = ("CREATE TABLE IF NOT EXISTS {s}._pg_sync (source text, table_name text, rows bigint, fingerprint text, "
         "columns text, synced_at timestamptz, PRIMARY KEY (source, table_name))")


# Indexes, by table (its Postgres name, in any schema), built on the copy before it is swapped in, so no reader ever
# sees the table without them (kubernetes-config#347, 21 December 2026: Postgres had none, and every page scanned whole
# tables). Each entry is the column list of one index. Every copied table is also ANALYZEd before the swap: a table made
# by CREATE TABLE AS has no statistics until autovacuum reaches it, and the planner guesses.
INDEXES = {
    "lifeboat_check": ["item_id, checked_at DESC"],
    "lifeboat_accountcheck": ["lower(account), verified_at DESC"],
    "lifeboat_runs": ["run_id"],
    "hist_organizationitems": ['"item id", last_seen DESC', "last_seen"],
    "hist_organizationmembers": ["lower(username)", "last_seen"],
    "hist_entraid_status": ["lower(username)"],
    "dash_item": ["item_id", "key"],
    "dash_account": ["key"],
    "agol_itemdeps": ["depends_on", "item_id"],
    "agol_group": ["group_id, read_at DESC"],
    "credits_usage": ["day", "username"],
    "credits_usagekind": ["day"],
    "snap_memberstatus": ["as_of, run_id", "lower(trim(username))"],
}


def index_sql(schema, table, final):
    """CREATE INDEX statements for table (the copy, under its temporary name) as INDEXES lists them for final (the name
    it is swapped in under). Names are unique per schema, so each carries a hash of the table, columns and time."""
    out = []
    for cols in INDEXES.get(final, []):
        h = hashlib.sha1(f"{final}|{cols}|{time.time_ns()}".encode()).hexdigest()[:12]
        out.append(f"CREATE INDEX {q(f'ix_{final[:40]}_{h}')} ON {schema}.{q(table)} ({cols})")
    return out


def q(name):
    return '"' + str(name).replace('"', '""') + '"'


def lit(value):
    """A Postgres literal, for the one statement that swaps a table in (postgres_execute takes no parameters)."""
    if value is None:
        return "NULL"
    if isinstance(value, (int, float)):
        return repr(value)
    return "'" + str(value).replace("'", "''") + "'"


def cast_for_postgres(column, duck_type):
    """The select expression for one column: as it is, or converted to a type Postgres has. Nested values (STRUCT, MAP,
    UNION, lists of them) become JSON text; ENUM becomes text; unsigned and 128-bit integers become numbers wide
    enough; nanosecond timestamps lose what Postgres cannot hold."""
    t = duck_type.upper()
    col, out = q(column), q(pg_name(column))   # named in lower case in Postgres (pg_name)
    if t.startswith(("STRUCT", "MAP", "UNION")) or re.search(r"\b(STRUCT|MAP|UNION)\(", t) or t == "JSON":
        return f"CAST(to_json({col}) AS VARCHAR) AS {out}"
    if t.startswith("ENUM"):
        return f"CAST({col} AS VARCHAR) AS {out}"
    if t in _SIMPLE:
        return f"CAST({col} AS {_SIMPLE[t]}) AS {out}"
    if t.endswith("[]") and t[:-2] in _SIMPLE:
        return f"CAST({col} AS {_SIMPLE[t[:-2]]}[]) AS {out}"
    return col if column == pg_name(column) else f"{col} AS {out}"


def pg_name(name):
    """A table's or column's name in Postgres: lower case, Postgres's own convention, so plain Postgres SQL needs no
    quotes for most names (8 December 2026, phase 4). DuckDB ignores case in names, so no two can differ only by it."""
    return str(name).lower()


def tables(con, catalog):
    return [r[0] for r in con.execute("SELECT table_name FROM information_schema.tables WHERE table_catalog = ? AND "
                                      "table_schema = 'main' AND table_type = 'BASE TABLE' ORDER BY 1", [catalog]).fetchall()]


def columns(con, catalog, name):
    return con.execute("SELECT column_name, data_type FROM information_schema.columns WHERE table_catalog = ? AND "
                       "table_schema = 'main' AND table_name = ? ORDER BY ordinal_position", [catalog, name]).fetchall()


def fingerprint(con, catalog, name):
    """(rows, fingerprint, columns): what the table holds, cheaply (a million rows in a hundredth of a second). Order
    does not count; a changed value, an added or repeated row, or a changed column does."""
    # the alias is the whole row; a name no table has as a column (a column "t" would be hashed instead of the row)
    rows, total = con.execute(f"SELECT COUNT(*), COALESCE(SUM(hash(_whole_row_)::HUGEINT), 0) FROM {q(catalog)}.main.{q(name)} AS _whole_row_").fetchone()
    cols = "; ".join(f"{c} {t}" for c, t in columns(con, catalog, name))
    return rows, f"{FORMAT}:{rows}:{total}", cols


def temp_name(name):
    name = pg_name(name)
    n = f"{name}__sync"
    return n if len(n) <= 63 else f"{name[:44]}__sync_{hashlib.sha1(name.encode()).hexdigest()[:10]}"


def attach(con):
    """Attaches Postgres to con as pg (the extension: in the image; downloaded where it may be, as in CI). con must be
    writable (a read-only DuckDB attaches Postgres read-only: 8 December 2026)."""
    ext = os.environ.get("DUCKDB_EXTENSION_DIRECTORY")
    if ext:
        con.execute(f"SET extension_directory = {lit(ext)}")
    try:
        con.execute("LOAD postgres")
    except Exception:
        con.execute("INSTALL postgres")
        con.execute("LOAD postgres")
    con.execute("ATTACH '' AS pg (TYPE postgres)")   # libpq reads PGHOST, PGDATABASE, PGUSER, PGPASSWORD


def sync(con, source="job", schema="public", only=None, force=False, target="pg", quiet=False, catalog=None, exclude=()):
    """Copies into Postgres (schema) every table of con's own database that changed since its last copy; only: just
    these tables; force: every table, changed or not. con: a writable DuckDB connection to the writer's database (or,
    with catalog, a writable one with that database attached, e.g. read-only, as tools/pg_load.py does). exclude:
    tables never copied, and dropped from Postgres if an earlier copy put them there (a large working table nothing
    else reads: the sweep's LIFEBOAT_Items, 8 December 2026, whose 4.8 million rows took 73 s after every batch).
    target: an attached catalog to copy into instead of attaching Postgres (the tests, with a DuckDB file standing in).
    Returns {"copied": [...], "same": n, "dropped": [...], "failed": [...], "seconds": s}; never raises."""
    out = {"copied": [], "same": 0, "dropped": [], "failed": [], "seconds": 0.0}
    if target == "pg" and not agol_pg.configured():
        return out
    t0 = time.time()
    attached = False
    try:
        catalog = catalog or con.execute("SELECT current_database()").fetchone()[0]
        home = con.execute("SELECT current_database()").fetchone()[0]
        if target == "pg":
            attach(con)
            attached = True
        is_pg = con.execute("SELECT type FROM duckdb_databases() WHERE database_name = ?", [target]).fetchone()[0] == "postgres"

        def run(sql):
            """One statement, or several in one transaction, run by Postgres itself (or DuckDB, in the tests)."""
            if is_pg:
                con.execute(f"CALL postgres_execute({lit(target)}, {lit(sql)})")
            else:
                con.execute(f"USE {q(target)}")
                try:
                    con.execute("BEGIN")
                    for part in [p for p in sql.split(";\n") if p.strip()]:
                        con.execute(part)
                    con.execute("COMMIT")
                except Exception:
                    con.execute("ROLLBACK")
                    raise
                finally:
                    con.execute(f"USE {q(home)}")

        s = q(schema) if is_pg else "main"
        if is_pg:
            run(f"CREATE SCHEMA IF NOT EXISTS {s}")
        run(STATE.format(s=s) if is_pg else STATE.format(s=s).replace(" double precision", " DOUBLE").replace("timestamptz", "TIMESTAMPTZ"))
        run(LOG.format(s=s) if is_pg else LOG.format(s=s).replace(" double precision", " DOUBLE").replace("timestamptz", "TIMESTAMPTZ"))
        if is_pg:
            con.execute("CALL pg_clear_cache()")
        where = f"{q(target)}.{s}"
        known = {r[0]: r[1] for r in con.execute(f"SELECT table_name, fingerprint || '|' || columns FROM {where}._pg_sync "
                                                 "WHERE source = ?", [source]).fetchall()}
        names = [n for n in tables(con, catalog) if n not in exclude]
        todo = [n for n in names if not only or n in only]
        code = os.environ.get("AGOL_CODE_VERSION", "")

        def log(name, rows, seconds, outcome):
            try:
                con.execute(f"INSERT INTO {where}._pg_sync_log VALUES (now(), ?, ?, ?, ?, ?, ?)",
                            [source, name, rows, round(seconds, 2), outcome, code])
            except Exception:
                pass

        for name in todo:
            t1 = time.time()
            rows = None
            try:
                rows, fp, cols = fingerprint(con, catalog, name)
                if not force and known.get(name) == f"{fp}|{cols}":
                    out["same"] += 1
                    continue
                tmp = temp_name(name)
                select = ", ".join(cast_for_postgres(c, t) for c, t in columns(con, catalog, name))
                con.execute(f"DROP TABLE IF EXISTS {where}.{q(tmp)}")
                con.execute(f"CREATE TABLE {where}.{q(tmp)} AS SELECT {select} FROM {q(catalog)}.main.{q(name)}")
                there = con.execute(f"SELECT COUNT(*) FROM {where}.{q(tmp)}").fetchone()[0]
                if there != rows:
                    raise RuntimeError(f"{rows} rows here, {there} copied")
                if is_pg:   # indexes and statistics on the copy, before readers can see it (#347)
                    for stmt in index_sql(s, tmp, pg_name(name)) + [f"ANALYZE {s}.{q(tmp)}"]:
                        try:   # one that fails (a column this table does not have) leaves the copy without it, no more
                            run(stmt)
                        except Exception as e:
                            log(name, rows, 0, f"index skipped: {str(e)[:200]}")
                # swapped in with its fingerprint, in one transaction
                # (the copy under its DuckDB name, from before the lower case names, goes too)
                run(f"DROP TABLE IF EXISTS {s}.{q(name)};\nDROP TABLE IF EXISTS {s}.{q(pg_name(name))};\n"
                    f"ALTER TABLE {s}.{q(tmp)} RENAME TO {q(pg_name(name))};\n"
                    f"DELETE FROM {s}._pg_sync WHERE source = {lit(source)} AND table_name = {lit(name)};\n"
                    f"INSERT INTO {s}._pg_sync VALUES ({lit(source)}, {lit(name)}, {lit(int(rows))}, {lit(fp)}, {lit(cols)}, now())")
                if is_pg:
                    con.execute("CALL pg_clear_cache()")
                out["copied"].append(name)
                log(name, rows, time.time() - t1, "copied")
            except Exception as e:
                out["failed"].append(f"{name} ({str(e)[:160]})")
                log(name, rows, time.time() - t1, f"failed: {str(e)[:300]}")
        gone = set(known) - set(names) if not only else set(known) & set(exclude)
        if gone:
            for name in sorted(gone):   # gone from DuckDB, or excluded: gone from Postgres
                try:
                    run(f"DROP TABLE IF EXISTS {s}.{q(name)};\nDROP TABLE IF EXISTS {s}.{q(pg_name(name))};\n"
                        f"DELETE FROM {s}._pg_sync WHERE source = {lit(source)} AND table_name = {lit(name)}")
                    out["dropped"].append(name)
                    log(name, 0, 0, "dropped")
                except Exception as e:
                    out["failed"].append(f"{name} (drop: {str(e)[:160]})")
    except Exception as e:
        out["failed"].append(f"(sync: {str(e)[:300]})")
    finally:
        if attached:
            try:
                con.execute("DETACH pg")
            except Exception:
                pass
    out["seconds"] = round(time.time() - t0, 1)
    if not quiet and (out["copied"] or out["dropped"] or out["failed"]):
        print(f"  postgres ({schema}): {len(out['copied'])} table(s) copied, {out['same']} unchanged"
              + (f", {len(out['dropped'])} dropped" if out["dropped"] else "")
              + f", {out['seconds']} s" + (f"; FAILED: {'; '.join(out['failed'])}" if out["failed"] else ""), flush=True)
    return out
