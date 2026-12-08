"""The live progress of the long runs, in the cluster's PostgreSQL: phase 2 of the move to one database
(kubernetes-config#289; Dan, 8 December 2026: "start phase 2").

Why: the item dependencies run and the Lifeboat sweep each wrote where they are to a small JSON file on the site's
volume, and the site's pages asked for it every 15 seconds. Here each report is also saved as a row, and Postgres tells
every listening site at once (NOTIFY), so a page changes the moment a run reports, with no asking in between.

  live_progress       one row per run kind (job): the newest report, as the run wrote it (body, JSON)
  live_progress_log   every report, kept: how fast each run went, minute by minute (timings for the write-up, D-0178)

The runs write with publish() (user agol_jobs); the site reads with latest() and hears changes with listen()
(user agol_site, read only: LISTEN needs no rights). Connection: the libpq variables PGHOST, PGPORT, PGDATABASE, PGUSER
and PGPASSWORD. With them unset (the workstation, the tests) nothing here does anything, and the JSON files stay the
only record. A failure here never stops a run: it is printed, and Postgres is tried again after RETRY_SECONDS.

Reads nothing from and writes nothing to ArcGIS Online.
"""
import json
import os
import sys
import threading
import time

CHANNEL = "agol_live"   # NOTIFY channel; the payload is the job's name
JOBS = ("item-dependencies", "lifeboat-sweep")
RETRY_SECONDS = 60

SCHEMA = (
    "CREATE TABLE IF NOT EXISTS live_progress (job text PRIMARY KEY, at timestamptz NOT NULL, state text, body jsonb NOT NULL)",
    "CREATE TABLE IF NOT EXISTS live_progress_log (job text NOT NULL, at timestamptz NOT NULL, state text, body jsonb NOT NULL)",
    "CREATE INDEX IF NOT EXISTS live_progress_log_job_at ON live_progress_log (job, at)",
)

_lock = threading.Lock()
_conn = [None]
_failed_at = [0.0]


def configured():
    return all(os.environ.get(v) for v in ("PGHOST", "PGDATABASE", "PGUSER", "PGPASSWORD"))


def connect(name="agol"):
    import psycopg   # only where Postgres is configured (the image has it; the workstation need not)
    return psycopg.connect("", autocommit=True, connect_timeout=5, application_name=name)


def _ready(name):
    """This process's connection, opened (and the tables made) on first use, or None while Postgres is failing."""
    if _conn[0] is not None and not _conn[0].closed:
        return _conn[0]
    if time.time() - _failed_at[0] < RETRY_SECONDS:
        return None
    c = connect(name)
    for sql in SCHEMA:
        try:
            c.execute(sql)
        except Exception:   # another process made it at the same moment
            pass
    _conn[0] = c
    return c


def publish(job, state):
    """Saves one report of a run (job: one of JOBS; state: the dict also written to its JSON file) and tells the
    listening sites. Returns True when saved; never raises."""
    if not configured():
        return False
    with _lock:
        try:
            c = _ready(f"agol {job}")
            if c is None:
                return False
            body = json.dumps(state, default=str)
            at = state.get("at")
            with c.transaction():
                c.execute("INSERT INTO live_progress (job, at, state, body) VALUES (%s, COALESCE(%s::timestamptz, now()), %s, %s::jsonb) "
                          "ON CONFLICT (job) DO UPDATE SET at = excluded.at, state = excluded.state, body = excluded.body",
                          (job, at, state.get("state"), body))
                c.execute("INSERT INTO live_progress_log (job, at, state, body) VALUES (%s, COALESCE(%s::timestamptz, now()), %s, %s::jsonb)",
                          (job, at, state.get("state"), body))
                c.execute("SELECT pg_notify(%s, %s)", (CHANNEL, job))   # sent when the transaction commits
            return True
        except Exception as e:
            print(f"  (postgres: progress not saved: {str(e)[:200]}; the progress file still is; trying again in "
                  f"{RETRY_SECONDS} s)", file=sys.stderr, flush=True)
            _failed_at[0] = time.time()
            try:
                if _conn[0] is not None:
                    _conn[0].close()
            except Exception:
                pass
            _conn[0] = None
            return False


_read_lock = threading.Lock()
_read_conn = [None]
_read_failed_at = [0.0]


def latest(job):
    """The newest report of a run, as saved by publish() (a dict, with "at"), or None (not configured, no row yet, or
    Postgres not answering: the caller then has the JSON file)."""
    if not configured() or time.time() - _read_failed_at[0] < RETRY_SECONDS:
        return None   # not configured, or failing: no page waits on it meanwhile
    with _read_lock:
        for attempt in range(2):   # a connection dropped since the last request is opened again once
            try:
                if _read_conn[0] is None or _read_conn[0].closed:
                    _read_conn[0] = connect("agol site")
                row = _read_conn[0].execute("SELECT body FROM live_progress WHERE job = %s", (job,)).fetchone()
                return row[0] if row else None
            except Exception as e:
                if type(e).__name__ == "UndefinedTable":   # no run has reported yet: not a failure, nothing to wait out
                    return None
                try:
                    _read_conn[0].close()
                except Exception:
                    pass
                _read_conn[0] = None
        _read_failed_at[0] = time.time()
        return None


def listen(on_change, stop=None):
    """Calls on_change(job) for every report saved, and on_change(None) on each (re)connection (so a page refreshes
    after a gap). Runs until stop (a threading.Event) is set; reconnects by itself. For a background thread."""
    while not (stop and stop.is_set()):
        try:
            c = connect("agol site listener")
            c.execute(f"LISTEN {CHANNEL}")
            on_change(None)
            while not (stop and stop.is_set()):
                for note in c.notifies(timeout=30):
                    on_change(note.payload)
                c.execute("SELECT 1")   # a connection gone quiet is noticed here, and opened again
        except Exception as e:
            print(f"postgres listener: {str(e)[:200]}; again in 10 s", file=sys.stderr, flush=True)
            if stop:
                stop.wait(10)
            else:
                time.sleep(10)
