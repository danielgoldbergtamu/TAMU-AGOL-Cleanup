"""The deletion ledger and the delete runs' facts in PostgreSQL, from the workstation: phase 5 of the move to one
database (kubernetes-config#289; Dan, 8 December 2026, D-0182: "1A, 2A, 3A").

The delete tools (delete_ledger.py, delete_live.py, delete_restore.py) run only on the maintainer's workstation, signed
in with his own ArcGIS sign-in; the cluster holds only a view-only ArcGIS Online account. They reach the cluster's
Postgres here:

  1A  through `kubectl port-forward` to agol-pg-rw, opened by this module for as long as the tool runs: Postgres stays
      closed to the network, and no web endpoint writes. They sign in as agol_ledger, whose password is read from the
      cluster's Secret agol-pg-ledger when the tunnel opens and is never written to disk. agol_ledger reads everything
      (pg_read_all_data) and writes only its own schema, "ledger".
  2A  a delete run's facts about accounts and items (delete_live.Facts) are read from Postgres (schemas site and public,
      the newest copied step), read-only, instead of a downloaded DuckDB copy (no longer made: phase 6, D-0184).
  3A  the ledger file on the workstation (data/lifeboat-check.duckdb) stays the record until phase 6. After every
      command of delete_ledger.py, and at most every PUSH_SECONDS during a live run, its DELETE_* tables are copied
      whole into schema ledger (agol_pg_sync, fingerprinted, so an unchanged table is not copied). The hand-over still
      brings the same tables into public by the next daily run, and tools/pg_compare_sweep.py (--ledger) compares the
      two, set by set.

A failure here never stops a delete tool: the copy is retried at the next push, and the DuckDB file stays the record.
Reads nothing from and writes nothing to ArcGIS Online.

    python tools/ledger_pg.py push        copy the ledger now (and print what was copied)
    python tools/ledger_pg.py check       open the tunnel, sign in, and print what Postgres holds
"""
import atexit
import base64
import os
import re
import subprocess
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

NAMESPACE = "agol-cleanup"
SERVICE = "svc/agol-pg-rw"
SECRET = "agol-pg-ledger"
DATABASE = "agol"
SCHEMA = "ledger"
READERS = ("agol_jobs",)          # read schema ledger too: the daily run compares it (agol_site reads every table)
PUSH_SECONDS = 60
LEDGER_DB = os.path.join(ROOT, "data", "lifeboat-check.duckdb")
_state = {"proc": None, "env": None, "last": 0.0, "error": None, "old": []}


def kubectl(*args, timeout=60):
    return subprocess.run(["kubectl", "-n", NAMESPACE, *args], capture_output=True, text=True, timeout=timeout)


def close():
    for p in [_state["proc"], *_state["old"]]:
        if p and p.poll() is None:
            p.terminate()
    _state.update(proc=None, env=None, old=[])


def tunnel(fresh=False):
    """Opens the port-forward once per process and sets the PG* variables for it (this process only). Raises when the
    cluster cannot be reached. fresh: open a new port-forward for the next connection, leaving the old one open for any
    connection still using it. On the workstation a port-forward stops passing NEW connections once its first one has
    closed, while kubectl keeps running (21 December 2026: the ledger copy's second attach, for the readers' GRANT,
    failed after every dry run, live run and restore that day), so every attach goes through a fresh one."""
    p = _state["proc"]
    if _state["env"] and p and p.poll() is None and not fresh:
        return _state["env"]
    if p and p.poll() is None:
        _state["old"].append(p)
    sec = kubectl("get", "secret", SECRET, "-o", "jsonpath={.data.username} {.data.password}")
    if sec.returncode != 0 or len(sec.stdout.split()) != 2:
        raise RuntimeError(f"could not read Secret {SECRET}: {(sec.stderr or sec.stdout).strip()[:200]}")
    user, password = (base64.b64decode(x).decode() for x in sec.stdout.split())
    proc = subprocess.Popen(["kubectl", "-n", NAMESPACE, "port-forward", SERVICE, ":5432"],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    line = proc.stdout.readline()            # Forwarding from 127.0.0.1:53211 -> 5432
    m = re.search(r"127\.0\.0\.1:(\d+)", line)
    if not m:
        proc.kill()
        raise RuntimeError(f"kubectl port-forward did not start: {(line or proc.stderr.read() or '').strip()[:200]}")
    threading.Thread(target=lambda: [None for _ in proc.stdout], daemon=True).start()   # keep its pipe drained
    env = {"PGHOST": "127.0.0.1", "PGPORT": m.group(1), "PGDATABASE": DATABASE, "PGUSER": user, "PGPASSWORD": password,
           "PGSSLMODE": "prefer"}
    os.environ.update(env)
    if not _state["proc"] and not _state["old"]:
        atexit.register(close)
    _state.update(proc=proc, env=env)
    return env


def connect_read(name="agol delete facts"):
    """A read-only Postgres session on the site's and the job's tables (search path site, public)."""
    import psycopg
    tunnel(fresh=True)
    return psycopg.connect("", autocommit=True, connect_timeout=10, application_name=name,
                           options="-c search_path=site,public -c default_transaction_read_only=on")


def ledger_tables(con):
    return [t for (t,) in con.execute("SELECT table_name FROM information_schema.tables WHERE table_schema = 'main' "
                                      "AND table_type = 'BASE TABLE' AND upper(table_name) LIKE 'DELETE\\_%' ESCAPE '\\' "
                                      "ORDER BY 1").fetchall()]


def wanted(path):
    """Whether a ledger file is the workstation's own (data/lifeboat-check.duckdb): only that one is copied, never a
    test's or another file given with --db. AGOL_LEDGER_PG=off turns the copy off."""
    return (os.environ.get("AGOL_LEDGER_PG", "on").lower() != "off" and bool(path)
            and os.path.normcase(os.path.abspath(path)) == os.path.normcase(os.path.abspath(LEDGER_DB)))


def push(con, now=True, quiet=True):
    """Copies the ledger tables of con (a writable DuckDB connection to the ledger file) into schema ledger. now=False:
    only if the last push is PUSH_SECONDS old (during a live run). Returns agol_pg_sync's result, or None when skipped
    or the cluster could not be reached. Never raises."""
    if not now and time.time() - _state["last"] < PUSH_SECONDS:
        return None
    _state["last"] = time.time()
    try:
        names = ledger_tables(con)
        if not names:   # nothing recorded yet (and an empty only= would mean every table)
            return None
        tunnel(fresh=True)
        import agol_pg_sync
        r = agol_pg_sync.sync(con, source="ledger", schema=SCHEMA, only=names, quiet=True)
        if r["copied"]:
            readable(con)
        _state["error"] = "; ".join(r["failed"]) or None
    except Exception as e:
        r, _state["error"] = None, f"{type(e).__name__}: {str(e)[:200]}"
    if _state["error"] and not quiet:
        print(f"  (the ledger was not copied to Postgres: {_state['error']}. The file here stays the record; "
              f"the next command copies it.)", flush=True)
    elif r and not quiet:
        print(f"  ledger to Postgres: {len(r['copied'])} table(s) copied, {r['same']} unchanged, {r['seconds']} s", flush=True)
    return r


def readable(con):
    """Lets READERS read schema ledger (its tables are new after every copy, so granted again each time)."""
    import agol_pg_sync
    tunnel(fresh=True)
    agol_pg_sync.attach(con)
    try:
        for who in READERS:
            con.execute("CALL postgres_execute('pg', " + agol_pg_sync.lit(
                f"GRANT USAGE ON SCHEMA {SCHEMA} TO {who};\nGRANT SELECT ON ALL TABLES IN SCHEMA {SCHEMA} TO {who}") + ")")
    except Exception:
        pass   # a reader that does not exist yet: the comparison waits
    finally:
        con.execute("DETACH pg")


def push_file(path=LEDGER_DB, quiet=False):
    """push() for the ledger file, opened here (after a command, once its own connection is closed)."""
    import duckdb
    if not wanted(path) or not os.path.exists(path):
        return None
    with duckdb.connect(path) as con:
        return push(con, quiet=quiet)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    what = argv[0] if argv else "check"
    if what == "push":
        r = push_file()
        return 0 if r and not r["failed"] else 1
    with connect_read("agol ledger check") as c:
        print(f"signed in as {c.execute('SELECT current_user').fetchone()[0]} through 127.0.0.1:{os.environ['PGPORT']}")
        for s, t, n in c.execute("SELECT table_schema, table_name, (xpath('/row/n/text()', query_to_xml("
                                 "format('SELECT COUNT(*) AS n FROM %I.%I', table_schema, table_name), false, true, '')))[1]::text "
                                 "FROM information_schema.tables WHERE table_schema = 'ledger' ORDER BY 2").fetchall():
            print(f"  {s}.{t}: {n} rows")
    return 0


if __name__ == "__main__":
    sys.exit(main())
