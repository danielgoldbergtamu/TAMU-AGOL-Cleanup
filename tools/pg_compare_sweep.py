"""Compares, in Postgres, the sweep's own results with what the hand-over delivered to the job database: whether the
hand-over inbox can be retired (kubernetes-config#289 phase 3, D-0180).

Why: the sweep's results reach the job database through the hand-over inbox (lifeboat_export.py writes a file per run;
pipeline_daily.lifeboat_results takes in the rows it does not have), and the delete gate reads them there. Since
phase 3 the sweep also copies its own tables into Postgres schema "sweep" (agol_pg_sync), and the job database's are
copied into "public". Before the inbox goes, the two must agree, run by run, for a week.

For each table with a run_id that both have (LIFEBOAT_Check, LIFEBOAT_Runs, LIFEBOAT_AccountCheck,
LIFEBOAT_GroupCheck) and each run the sweep has handed over (sweep.sweep_handedover): the rows of that run on each
side, counted and digested over the columns both sides have (md5 of every row's text, in order). A run agrees when both
match; is "not taken in yet" when the job database has none of its rows, or only some of them and nothing else (handed
over after the last daily run took the inbox in); and differs otherwise. Each check is recorded in public._pg_compare, with the runs that differ by name.

Plain Postgres SQL (psycopg), the way every writer will go in the end (1C). Reads only; writes only _pg_compare. Reads
nothing from and writes nothing to ArcGIS Online.

    python tools/pg_compare_sweep.py          prints the result; exits 1 when any run differs
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import agol_pg  # noqa: E402

# their names in Postgres: lower case (agol_pg_sync.pg_name)
TABLES = ("lifeboat_check", "lifeboat_runs", "lifeboat_accountcheck", "lifeboat_groupcheck")
# the deletion ledger's, compared set by set (compare_ledger)
LEDGER_TABLES = ("delete_set", "delete_action", "delete_restore", "delete_works", "delete_evidence")
RECORD = ("CREATE TABLE IF NOT EXISTS public._pg_compare (checked_at timestamptz NOT NULL DEFAULT now(), table_name text, "
          "runs_agree integer, runs_not_taken_in integer, runs_differ integer, differing text, code_version text)")


def q(name):
    return '"' + name.replace('"', '""') + '"'


def columns(c, schema, table):
    return [r[0] for r in c.execute("SELECT column_name FROM information_schema.columns WHERE table_schema = %s AND "
                                    "table_name = %s ORDER BY ordinal_position", (schema, table)).fetchall()]


def per_run(c, schema, table, cols, runs, key="run_id"):
    """{key value: (rows, digest)} for those runs (or sets), over those columns."""
    row = "ROW(" + ", ".join(q(x) for x in cols) + ")::text"
    sql = (f"SELECT {q(key)}, COUNT(*), md5(string_agg(md5({row}), '' ORDER BY md5({row}))) "
           f"FROM {q(schema)}.{q(table)} WHERE {q(key)} = ANY(%s) GROUP BY {q(key)}")
    return {r[0]: (r[1], r[2]) for r in c.execute(sql, (runs,)).fetchall()}


def has_table(c, schema, table):
    return bool(c.execute("SELECT 1 FROM information_schema.tables WHERE table_schema = %s AND table_name = %s",
                          (schema, table)).fetchone())


def behind(c, mine_schema, job, table, cols, key, value):
    """Whether the job database holds only rows that mine_schema holds too, for this run or set: the hand-over is behind
    (8 December 2026: a restore recorded after the last hand-over), not in disagreement."""
    row = "ROW(" + ", ".join(q(x) for x in cols) + ")::text"
    return c.execute(f"SELECT COUNT(*) FROM (SELECT {row} FROM {q(job)}.{q(table)} WHERE {q(key)} = %s EXCEPT ALL "
                     f"SELECT {row} FROM {q(mine_schema)}.{q(table)} WHERE {q(key)} = %s) x", (value, value)).fetchone()[0] == 0


def _compare(c, mine_schema, job, tables, key, runs, label, record):
    """[(label + table, agree, not_taken_in, differ, [differing])] of each table, run (or set) by run, and recorded."""
    out = []
    for t in tables:
        mine, theirs = columns(c, mine_schema, t), columns(c, job, t)
        if key not in mine:
            continue
        if key not in theirs:   # not handed over at all yet: every run is "not taken in"
            out.append((label + t, 0, len(per_run(c, mine_schema, t, mine, runs, key)), 0, []))
            continue
        cols = [x for x in mine if x in theirs]
        s, j = per_run(c, mine_schema, t, cols, runs, key), per_run(c, job, t, cols, runs, key)
        agree, not_yet, differ = 0, 0, []
        for r in runs:
            if r not in s:
                continue   # a run with no rows in this table (a run checks no groups, say)
            if r not in j:
                not_yet += 1
            elif s[r] == j[r]:
                agree += 1
            elif behind(c, mine_schema, job, t, cols, key, r):
                not_yet += 1   # every row the job database has is here: the rest is not handed over yet
            else:
                differ.append(f"{r} ({s[r][0]} rows in {mine_schema}, {j[r][0]} in the job database)")
        out.append((label + t, agree, not_yet, len(differ), differ))
    if record and out:
        with c.transaction():
            c.execute(RECORD.replace("public.", q(job) + "."))
            for t, a, n, d, which in out:
                c.execute(f"INSERT INTO {q(job)}._pg_compare (table_name, runs_agree, runs_not_taken_in, runs_differ, differing, "
                          "code_version) VALUES (%s, %s, %s, %s, %s, %s)",
                          (t, a, n, d, "; ".join(which)[:4000], os.environ.get("AGOL_CODE_VERSION", "")))
    return out


def compare(c, record=True, sweep="sweep", job="public"):
    """[(table, agree, not_taken_in, differ, [differing runs])] and, with record, each one saved to <job>._pg_compare.
    sweep, job: the two schemas (other names in the tests)."""
    if not has_table(c, sweep, "sweep_handedover"):
        return []
    runs = [r[0] for r in c.execute(f"SELECT DISTINCT run_id FROM {q(sweep)}.sweep_handedover").fetchall()]
    return _compare(c, sweep, job, TABLES, "run_id", runs, "", record)


def compare_ledger(c, record=True, ledger="ledger", job="public"):
    """The deletion ledger as the workstation copied it (schema ledger, tools/ledger_pg.py; D-0182, 3A) against what the
    hand-over brought into the job database, set by set: the same result as compare(), its tables named ledger.*.
    Nothing to compare until the first copy, or when this role may not read schema ledger yet."""
    try:
        if not has_table(c, ledger, "delete_set"):
            return []
        sets = [r[0] for r in c.execute(f"SELECT set_id FROM {q(ledger)}.delete_set").fetchall()]
    except Exception:
        return []
    return _compare(c, ledger, job, LEDGER_TABLES, "set_id", sets, "ledger.", record)


def report(out, what="sweep"):
    if not out:
        return f"{what} against hand-over: nothing to compare yet (its tables are not in Postgres)"
    return f"{what} against hand-over: " + "; ".join(
        f"{t} {a} runs agree, {n} not taken in yet, {d} differ" + (f" ({', '.join(w[:3])}{' ...' if len(w) > 3 else ''})" if w else "")
        for t, a, n, d, w in out)


def main():
    if not agol_pg.configured():
        raise SystemExit("PGHOST, PGDATABASE, PGUSER and PGPASSWORD must be set; nothing was compared")
    with agol_pg.connect("agol compare sweep") as c:
        out = compare(c)
        led = compare_ledger(c)
    print(report(out), flush=True)
    print(report(led, "ledger"), flush=True)
    return 1 if any(d for _, _, _, d, _ in out + led) else 0


if __name__ == "__main__":
    sys.exit(main())
