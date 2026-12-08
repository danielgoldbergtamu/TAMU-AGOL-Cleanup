"""Compares, in Postgres, the sweep's own results with what the hand-over delivered to the job database: whether the
hand-over inbox can be retired (kubernetes-config#289 phase 3, D-0180).

Why: the sweep's results reach the job database through the hand-over inbox (lifeboat_export.py writes a file per run;
pipeline_daily.lifeboat_results takes in the rows it does not have), and the delete gate reads them there. Since
phase 3 the sweep also copies its own tables into Postgres schema "sweep" (agol_pg_sync), and the job database's are
copied into "public". Before the inbox goes, the two must agree, run by run, for a week.

For each table with a run_id that both have (LIFEBOAT_Check, LIFEBOAT_Runs, LIFEBOAT_AccountCheck,
LIFEBOAT_GroupCheck) and each run the sweep has handed over (sweep.sweep_handedover): the rows of that run on each
side, counted and digested over the columns both sides have (md5 of every row's text, in order). A run agrees when both
match; is "not taken in yet" when the job database has none of its rows (handed over after the last daily run took the
inbox in); and differs otherwise. Each check is recorded in public._pg_compare, with the runs that differ by name.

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
RECORD = ("CREATE TABLE IF NOT EXISTS public._pg_compare (checked_at timestamptz NOT NULL DEFAULT now(), table_name text, "
          "runs_agree integer, runs_not_taken_in integer, runs_differ integer, differing text, code_version text)")


def q(name):
    return '"' + name.replace('"', '""') + '"'


def columns(c, schema, table):
    return [r[0] for r in c.execute("SELECT column_name FROM information_schema.columns WHERE table_schema = %s AND "
                                    "table_name = %s ORDER BY ordinal_position", (schema, table)).fetchall()]


def per_run(c, schema, table, cols, runs):
    """{run_id: (rows, digest)} for those runs, over those columns."""
    row = "ROW(" + ", ".join(q(x) for x in cols) + ")::text"
    sql = (f"SELECT run_id, COUNT(*), md5(string_agg(md5({row}), '' ORDER BY md5({row}))) "
           f"FROM {q(schema)}.{q(table)} WHERE run_id = ANY(%s) GROUP BY run_id")
    return {r[0]: (r[1], r[2]) for r in c.execute(sql, (runs,)).fetchall()}


def compare(c, record=True, sweep="sweep", job="public"):
    """[(table, agree, not_taken_in, differ, [differing runs])] and, with record, each one saved to <job>._pg_compare.
    sweep, job: the two schemas (other names in the tests)."""
    out = []
    if "sweep_handedover" not in [r[0] for r in c.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = %s", (sweep,)).fetchall()]:
        return out
    runs = [r[0] for r in c.execute(f"SELECT DISTINCT run_id FROM {q(sweep)}.sweep_handedover").fetchall()]
    for t in TABLES:
        mine, theirs = columns(c, sweep, t), columns(c, job, t)
        if "run_id" not in mine or "run_id" not in theirs:
            continue
        cols = [x for x in mine if x in theirs]
        s, j = per_run(c, sweep, t, cols, runs), per_run(c, job, t, cols, runs)
        agree, not_yet, differ = 0, 0, []
        for r in runs:
            if r not in s:
                continue   # a run with no rows in this table (a run checks no groups, say)
            if r not in j:
                not_yet += 1
            elif s[r] == j[r]:
                agree += 1
            else:
                differ.append(f"{r} ({s[r][0]} rows in the sweep, {j[r][0]} in the job database)")
        out.append((t, agree, not_yet, len(differ), differ))
    if record and out:
        with c.transaction():
            c.execute(RECORD.replace("public.", q(job) + "."))
            for t, a, n, d, which in out:
                c.execute(f"INSERT INTO {q(job)}._pg_compare (table_name, runs_agree, runs_not_taken_in, runs_differ, differing, "
                          "code_version) VALUES (%s, %s, %s, %s, %s, %s)",
                          (t, a, n, d, "; ".join(which)[:4000], os.environ.get("AGOL_CODE_VERSION", "")))
    return out


def report(out):
    if not out:
        return "sweep against hand-over: nothing to compare yet (the sweep's tables are not in Postgres)"
    return "sweep against hand-over: " + "; ".join(
        f"{t} {a} runs agree, {n} not taken in yet, {d} differ" + (f" ({', '.join(w[:3])}{' ...' if len(w) > 3 else ''})" if w else "")
        for t, a, n, d, w in out)


def main():
    if not agol_pg.configured():
        raise SystemExit("PGHOST, PGDATABASE, PGUSER and PGPASSWORD must be set; nothing was compared")
    with agol_pg.connect("agol compare sweep") as c:
        out = compare(c)
    print(report(out), flush=True)
    return 1 if any(d for _, _, _, d, _ in out) else 0


if __name__ == "__main__":
    sys.exit(main())
