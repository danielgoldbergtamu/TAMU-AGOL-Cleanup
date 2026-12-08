"""Compares the site's answers from PostgreSQL (dashboard/queries_pg.py) with its answers from the DuckDB copy
(dashboard/queries.py): whether the site can switch to Postgres (kubernetes-config#289 phase 4, D-0181).

Every view, keyed view and listing the site serves is asked with the same arguments of both, and the answers compared
value by value (numbers to 1e-6). A difference is printed with where it is; a list that holds the same values in
another order is reported as "order only". Each case's time on each side is printed too (D-0178: timings are kept).

Reads only: the DuckDB copy read-only, Postgres in a read-only session. Nothing reaches ArcGIS Online. Run where both
are at hand, the web pod (its PG* variables are the site's own, agol_site):

    python tools/pg_compare_site.py [--duckdb /data/out/agol-serve.duckdb] [--only overview]
exits 1 when any case differs.
"""
import argparse
import json
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for p in (os.path.join(ROOT, "dashboard"), os.path.join(ROOT, "tools"), ROOT):
    if p not in sys.path:
        sys.path.insert(0, p)


def norm(x):
    """A value as the site's JSON gives it."""
    return json.loads(json.dumps(x, default=str))


def diff(a, b, path="", out=None, limit=6):
    """Where a and b differ: [(path, a, b)], at most limit."""
    out = [] if out is None else out
    if len(out) >= limit:
        return out
    if isinstance(a, dict) and isinstance(b, dict):
        for k in sorted(set(a) | set(b), key=str):
            if k not in a or k not in b:
                out.append((f"{path}.{k}", a.get(k, "<absent>"), b.get(k, "<absent>")))
            else:
                diff(a[k], b[k], f"{path}.{k}", out, limit)
            if len(out) >= limit:
                break
    elif isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            out.append((f"{path} (length)", len(a), len(b)))
        elif a != b and sorted(map(json.dumps, a)) == sorted(map(json.dumps, b)):
            out.append((f"{path} (order only)", "", ""))
        else:
            for i, (x, y) in enumerate(zip(a, b)):
                diff(x, y, f"{path}[{i}]", out, limit)
                if len(out) >= limit:
                    break
    elif isinstance(a, (int, float)) and isinstance(b, (int, float)) and not isinstance(a, bool) and not isinstance(b, bool):
        if abs(a - b) > 1e-6 * max(1.0, abs(a), abs(b)):
            # a sum of floats in another order can round the other way in the last decimal the site keeps (GB to 3)
            out.append((path + (" (rounding)" if abs(a - b) <= 0.0011 else ""), a, b))
    elif a != b:
        out.append((path, a, b))
    return out


def cases(duck):
    """(name, function name, args, kwargs) for every case, with keys taken from the data."""
    import queries
    first = lambda sql: [r[0] for r in duck.execute(sql).fetchall()]
    out = []
    for v in queries.VIEWS:
        out += [(f"{v} full", v, (True,), {}), (f"{v} published", v, (False,), {})]
    for k in first("SELECT key FROM DASH_Account ORDER BY feature_gb DESC NULLS LAST LIMIT 3") \
            + first("SELECT key FROM DASH_Account WHERE person IS NOT NULL ORDER BY key LIMIT 2"):
        out.append((f"account {k[:3]}...", "account", (True, k), {}))
    for g in first("SELECT DISTINCT rgroup FROM DASH_GroupList WHERE rgroup IS NOT NULL ORDER BY 1"):
        out.append((f"group {g[:20]}", "group", (True, g), {}))
    for k in first("SELECT key FROM DASH_Scope WHERE edition = 'full' ORDER BY key LIMIT 3"):
        out += [(f"scope {k[:20]} full", "scope", (True, k), {}), (f"scope {k[:20]} published", "scope", (False, k), {})]
    for k in ("all:missing", "all:failed", "all:problems", "2018:missing", "2018-02:missing", "test-files:failed"):
        out.append((f"sweep_items {k}", "sweep_items", (True, k), {}))
    for kw in ({}, {"sort": "user", "desc": False}, {"sort": "last_login"}, {"sort": "lb_share"}, {"offset": 200},
               {"signin": "within 90 days"}, {"signin": "2014"}, {"classification": "current", "owns": "yes"},
               {"lifeboat": "every item backed up"}, {"lifeboat": "none backed up"}, {"q": "smith"}, {"groups": "yes"},
               {"sort": "joined", "desc": False}, {"csv_out": True}):
        out.append((f"account_list {kw}", "account_list", (True,), kw))
    for kw in ({}, {"sort": "title", "desc": False}, {"viewed": "over 5 years"}, {"lifeboat": "confirmed"},
               {"lifeboat": "owner substituted"}, {"lifeboat": "not checked", "sort": "created"}, {"q": "parcel"},
               {"owner_status": "current", "tier": "1"}, {"offset": 1000}):
        out.append((f"item_list {kw}", "item_list", (True,), kw))
    for kw in ({}, {"current": "yes"}, {"named_only": "no"}, {"sort": "not_current_share"}, {"q": "affiliation"}, {"csv_out": True}):
        out.append((f"entra_group_list {kw}", "entra_group_list", (True,), kw))
    for kw in ({}, {"kind": "item"}, {"release": "not yet"}, {"sort": "title", "desc": False}):
        out.append((f"removed_list {kw}", "removed_list", (True,), kw))
    for s in ("smi", "john", "gis", "zz"):
        out.append((f"search {s}", "search", (True, s), {}))
    for kw in ({}, {"affiliations": ["student"]}, {"owners": True}):
        out.append((f"contacts {kw}", "contacts", (True,), kw))
    for kw in ({}, {"date": "viewed", "never": True}, {"date": "modified", "year_from": 2015, "year_to": 2017},
               {"date": "created", "year_from": 2014, "year_to": 2015, "tiers": ["1", "2", "3"]}):
        out.append((f"selection {kw}", "selection", (True,), kw))
    for kind, sql in (("item", "SELECT item_id FROM LIFEBOAT_Evidence ORDER BY item_id LIMIT 2"),
                      ("account", "SELECT account FROM LIFEBOAT_AccountCheck ORDER BY verified_at DESC LIMIT 2"),
                      ("group", "SELECT group_id FROM LIFEBOAT_GroupCheck ORDER BY verified_at DESC LIMIT 2"),
                      ("set", "SELECT set_id FROM DELETE_Evidence ORDER BY set_id LIMIT 2")):
        try:
            keys = first(sql)
        except Exception:
            keys = []
        for k in keys:
            out.append((f"evidence {kind} {str(k)[:6]}...", "evidence", (True, kind, k), {}))
    return out


def run(fn, *a, **kw):
    t = time.time()
    try:
        return norm(fn(*a, **kw)), None, time.time() - t
    except Exception as e:
        return None, f"{type(e).__name__}: {str(e)[:300]}", time.time() - t


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--duckdb", default=os.path.join(os.environ.get("AGOL_OUTPUT_DIR", "."), "agol-serve.duckdb"))
    ap.add_argument("--only", action="append", help="only cases whose name starts with this (repeatable)")
    args = ap.parse_args(argv)
    import duckdb
    import queries
    import queries_pg
    duck = duckdb.connect(args.duckdb, read_only=True, config={"memory_limit": os.environ.get("AGOL_WEB_DB_MEMORY", "512MB")})
    pg = queries_pg.connect("agol compare site")
    bad, t_duck, t_pg = 0, 0.0, 0.0
    for name, fn, a, kw in cases(duck):
        if args.only and not any(name.startswith(o) for o in args.only):
            continue
        d, de, dt = run(getattr(queries, fn), duck.cursor(), *a, **kw)
        p, pe, pt = run(getattr(queries_pg, fn), pg, *a, **kw)
        t_duck, t_pg = t_duck + dt, t_pg + pt
        found = []
        if de or pe:
            if (de or "")[:40] != (pe or "")[:40]:
                found = [("error", de, pe)]
        else:
            found = diff(d, p)
        ok = not found or all("(order only)" in f[0] or "(rounding)" in f[0] for f in found)
        bad += not ok
        print(f"{'same ' if not found else 'ok~  ' if ok else 'DIFF '} {name}  duckdb {dt:.2f}s  postgres {pt:.2f}s", flush=True)
        for where, x, y in found:
            print(f"        {where}: duckdb {json.dumps(x, default=str)[:160]}  postgres {json.dumps(y, default=str)[:160]}")
    print(f"{bad} case(s) differ; duckdb {t_duck:.1f}s, postgres {t_pg:.1f}s in all", flush=True)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
