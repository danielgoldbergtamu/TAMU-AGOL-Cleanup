"""Tests of the timings kept for the write-up (Dan, 8 December 2026: "We need to keep track of how long everything takes
to run for the paper, especially the dependency graph and the backup checks"). Made-up ids; nothing signs in.
Run: python tests/test_timings.py"""
import datetime
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, ROOT)


def main():
    import agol_db  # noqa: F401  (loads .env first; the test's own settings come after)
    tmp = tempfile.mkdtemp()
    os.environ["AGOL_DUCKDB"] = os.path.join(tmp, "job.duckdb")
    os.environ["AGOL_REPORTS_DIR"] = tmp   # run folders go here, not into the repository
    os.environ["AGOL_DEPS_LIVE"] = os.path.join(tmp, "live.json")
    os.environ["AGOL_RUN_ID"] = "test-run"
    import duckdb
    con = duckdb.connect(os.environ["AGOL_DUCKDB"])
    con.execute('CREATE TABLE OrganizationItems_2026_12_08 ("Item ID" VARCHAR, "Item Type" VARCHAR, "Item Url" VARCHAR, "Date Modified" TIMESTAMP)')
    con.execute("INSERT INTO OrganizationItems_2026_12_08 VALUES " + ", ".join(f"('{c * 32}', 'Web Map', NULL, '2026-12-01')" for c in "abcde"))
    # an earlier run that was stopped: still "running" in the record
    con.execute("CREATE TABLE AGOL_ItemDepsRuns (started TIMESTAMP, finished TIMESTAMP, read INTEGER, errors INTEGER, links INTEGER, "
                "todo INTEGER, mapped INTEGER, eligible INTEGER, max_minutes DOUBLE, at_once INTEGER, run_id VARCHAR, status VARCHAR, "
                "last_word TIMESTAMP, code_version VARCHAR, item_seconds DOUBLE)")
    con.execute("INSERT INTO AGOL_ItemDepsRuns VALUES ('2026-12-08 08:41', NULL, 200, 0, 9, 5, 0, 5, 0, 6, 'old', 'running', "
                "'2026-12-08 09:00', '', 1)")
    con.close()

    import item_dependencies as dm
    dm.read_one = lambda row, catalog, by_url: (row[0], row[1], row[2], "ok", [], 0.25)   # no requests
    dm.main(["--max-minutes", "0"])
    con = duckdb.connect(os.environ["AGOL_DUCKDB"])
    runs = {r[0]: r[1:] for r in con.execute("SELECT run_id, status, finished, read, item_seconds FROM AGOL_ItemDepsRuns").fetchall()}
    assert runs["old"][0].startswith("stopped (no word after 2026-12-08 09:00"), runs
    status, finished, read, secs = runs["test-run"]
    assert status == "finished" and finished is not None and read == 5 and abs(secs - 1.25) < 0.06, runs
    assert con.execute("SELECT SUM(seconds) FROM AGOL_ItemDepsRead").fetchone()[0] == 1.25
    con.close()

    # the pipeline: each step's time, and a run left "running" is marked stopped (not this run's own parent)
    from TAMU_AGOL_Runs import Run
    os.environ.pop("AGOL_RUN_ID")
    con = duckdb.connect(os.environ["AGOL_DUCKDB"])
    first = Run(con, "daily")             # never finished: stopped
    second = Run(con, "dependencies")      # marks the first stopped
    os.environ["AGOL_RUN_ID"] = second.run_id
    child = Run(con, "catalog")            # a step's own run: its parent stays running
    t = datetime.datetime(2026, 12, 8, 9, 0)
    child.step_time("catalog", t, t + datetime.timedelta(seconds=90), 0)
    st = dict(con.execute("SELECT run_id, status FROM RUNS").fetchall())
    assert st[first.run_id] == "stopped (never finished)" and st[second.run_id] == "running", st
    assert con.execute("SELECT step, seconds, exit_code FROM RUN_Steps").fetchall() == [("catalog", 90.0, 0)]

    # the backup checks: what each run was given and how it ended
    import lifeboat_check as lc
    con.execute("CREATE TABLE LIFEBOAT_Runs (run_id VARCHAR, \"at\" TIMESTAMP)")
    lc.runs_columns(con)
    cols = {r[0] for r in con.execute("DESCRIBE LIFEBOAT_Runs").fetchall()}
    assert {"at_once", "workers", "code_version", "outcome"} <= cols, cols

    class A:
        workers = 6
    f = lc.run_facts(A, "stalled after 3 of 8")
    assert f["workers"] == 6 and f["at_once"] == lc.AGOL_AT_ONCE and f["outcome"].startswith("stalled")
    print("timings: all tests passed")


if __name__ == "__main__":
    main()
