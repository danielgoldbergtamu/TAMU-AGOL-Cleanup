"""Tests of the runs' live progress in Postgres (agol_pg.py, kubernetes-config#289 phase 2). Nothing signs in to
ArcGIS Online.

Without Postgres (the workstation): nothing is saved or read and nothing fails; the site takes the newer of Postgres's
report and the file's. With Postgres (PGHOST, PGDATABASE, PGUSER, PGPASSWORD set, and psycopg installed: the image
build's test job, against a throwaway Postgres): a report is saved and replaced, every report is kept in the log, a
read-only user (as the site's) reads it and hears it at once, and a Postgres that cannot be reached costs a run nothing.

Run: python tests/test_pg_live.py
"""
import datetime
import importlib
import os
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
PG_VARS = ("PGHOST", "PGPORT", "PGDATABASE", "PGUSER", "PGPASSWORD")


def without_postgres():
    saved = {v: os.environ.pop(v) for v in PG_VARS if v in os.environ}
    try:
        import agol_pg
        assert not agol_pg.configured()
        assert agol_pg.publish("item-dependencies", {"state": "running"}) is False
        assert agol_pg.latest("item-dependencies") is None
    finally:
        os.environ.update(saved)


def site_takes_the_newer():
    """web/app.py newest_report: the newer of Postgres's report and the file's; the file alone when Postgres has none."""
    try:
        import fastapi  # noqa: F401
    except ImportError:
        print("  (site part skipped: fastapi is not installed here)")
        return
    os.environ.setdefault("SESSION_SECRET", "test-only")
    sys.path.insert(0, os.path.join(ROOT, "web"))
    import agol_pg
    app = importlib.import_module("app")
    tmp = tempfile.mkdtemp()
    path = os.path.join(tmp, "live.json")
    old = datetime.datetime(2026, 12, 8, 10, 0, tzinfo=datetime.timezone.utc).isoformat()
    new = datetime.datetime(2026, 12, 8, 10, 5, tzinfo=datetime.timezone.utc).isoformat()
    real = agol_pg.latest
    try:
        assert app.newest_report("item-dependencies", [path]) is None
        open(path, "w").write('{"at": "%s", "state": "running", "read": 1}' % old)
        agol_pg.latest = lambda job: {"at": new, "state": "running", "read": 2}
        b = app.newest_report("item-dependencies", [path])
        assert b["read"] == 2 and b["source"] == "postgres", b
        agol_pg.latest = lambda job: {"at": old, "state": "running", "read": 0}
        open(path, "w").write('{"at": "%s", "state": "running", "read": 3}' % new)
        b = app.newest_report("item-dependencies", [path])
        assert b["read"] == 3 and b["source"] == "file", b
        agol_pg.latest = lambda job: None
        open(path, "w").write("not json")
        assert app.newest_report("item-dependencies", [path]) == "unreadable"
        agol_pg.latest = lambda job: {"at": new, "state": "running", "read": 4}
        assert app.newest_report("item-dependencies", [path])["read"] == 4   # a bad file does not hide a good report
    finally:
        agol_pg.latest = real


def with_postgres():
    if not all(os.environ.get(v) for v in ("PGHOST", "PGDATABASE", "PGUSER", "PGPASSWORD")):
        print("  (Postgres part skipped: PGHOST etc. not set)")
        return
    import psycopg
    import agol_pg
    admin = psycopg.connect("", autocommit=True)
    admin.execute("DROP TABLE IF EXISTS live_progress, live_progress_log")
    # a read-only user, as the site's agol_site (21-postgres.cluster.yaml: member of pg_read_all_data)
    admin.execute("DROP ROLE IF EXISTS test_site")
    admin.execute("CREATE ROLE test_site LOGIN PASSWORD 'test-only' IN ROLE pg_read_all_data")
    # before any run has reported (no table yet): no report, and the site does not stop asking Postgres for a minute
    agol_pg._read_conn[0], agol_pg._read_failed_at[0] = None, 0.0
    assert agol_pg.latest("item-dependencies") is None and agol_pg._read_failed_at[0] == 0.0

    heard, stop = [], threading.Event()
    site_env = {**os.environ, "PGUSER": "test_site", "PGPASSWORD": "test-only"}
    writer_env = dict(os.environ)

    def listen_as_site():
        os.environ.update(site_env)   # read at connect time only; the writer below connects first
        agol_pg.listen(heard.append, stop)

    assert agol_pg.publish("item-dependencies", {"at": "2026-12-08T10:00:00-06:00", "state": "running", "read": 0})
    t = threading.Thread(target=listen_as_site, daemon=True)
    t.start()
    for _ in range(100):
        if None in heard:
            break
        time.sleep(0.1)
    assert None in heard, "the listener did not connect"
    os.environ.update(writer_env)
    assert agol_pg.publish("item-dependencies", {"at": "2026-12-08T10:01:00-06:00", "state": "running", "read": 200,
                                                 "by_type": {"Web Map": [200, 0, 812, 0]}})
    assert agol_pg.publish("lifeboat-sweep", {"at": "2026-12-08T10:01:05-06:00", "state": "checking", "done": 5})
    for _ in range(100):
        if "item-dependencies" in heard and "lifeboat-sweep" in heard:
            break
        time.sleep(0.1)
    assert "item-dependencies" in heard and "lifeboat-sweep" in heard, heard
    stop.set()

    os.environ.update(site_env)
    agol_pg._read_conn[0] = None
    b = agol_pg.latest("item-dependencies")
    assert b["read"] == 200 and b["by_type"]["Web Map"] == [200, 0, 812, 0], b
    assert agol_pg.latest("lifeboat-sweep")["done"] == 5
    try:
        agol_pg._read_conn[0].execute("DELETE FROM live_progress")
        raise AssertionError("the site's user could change the progress")
    except psycopg.errors.InsufficientPrivilege:
        pass
    os.environ.update(writer_env)
    assert admin.execute("SELECT COUNT(*) FROM live_progress").fetchone()[0] == 2
    assert admin.execute("SELECT COUNT(*) FROM live_progress_log WHERE job = 'item-dependencies'").fetchone()[0] == 2

    # a Postgres that cannot be reached: the run is told nothing, waits at most the connect timeout, and is not retried
    # for RETRY_SECONDS
    agol_pg._conn[0].close()
    agol_pg._conn[0] = None
    os.environ["PGPORT"] = "1"
    t0 = time.time()
    assert agol_pg.publish("item-dependencies", {"state": "running"}) is False
    t1 = time.time()
    assert agol_pg.publish("item-dependencies", {"state": "running"}) is False
    assert time.time() - t1 < 0.5 and t1 - t0 < 15, (t1 - t0, time.time() - t1)
    os.environ.pop("PGPORT")
    os.environ.update(writer_env)
    print("  Postgres part passed")


def main():
    without_postgres()
    site_takes_the_newer()
    with_postgres()
    print("pg live: all tests passed")


if __name__ == "__main__":
    main()
