"""The dashboard's views, computed from PostgreSQL: what the website's API answers (web/app.py).

Each view takes an open psycopg connection whose search_path is "site, public" (connect()) and the edition:
named=True for the full edition, False for the published one, which never names a person or a layer. The job's tables
are copied into public after each step (agol_pg_sync, names in lower case) and the tables the site works out from them
are built in site (tools/pg_site_tables.py). Until kubernetes-config#289 phase 6 (D-0184) these were DuckDB SQL over a
copy the daily job published (agol-serve.duckdb); the plain Postgres SQL here was checked against them case by case.

Writing SQL here:
  - names are lower case, and "user" is quoted everywhere (in Postgres a bare user is the session's user);
  - placeholders are %s, so every literal % is written %% (rows() always passes its parameters);
  - TRY_CAST(text AS DATE) is as_date(), which gives NULL for anything not starting with a date;
  - integer / integer is integer division in Postgres, so shares cast to float8 first;
  - SUM of integers is numeric in Postgres (Decimal in Python): rows() gives it back as int or float;
  - never a correlated subquery over a large table: a grouped join;
  - every sorted list ends with a unique tiebreaker, so pages don't shift.

Reads only. Nothing here reaches ArcGIS Online.
"""
import datetime
import decimal
import json
import re

FEATURE_LIMIT_GB, ACCOUNT_LIMIT = 500, 15000

ITEM_COLUMNS = ["item_id", "title", "item_type", "feature_gb", "file_gb", "share", "last_viewed", "created"]

ITEM_ID_RE = re.compile(r"^[0-9a-f]{32}$")

GROUP_RULES = [("1.", lambda g, items: g.startswith("1.")), ("2.", lambda g, items: g.startswith("2.")),
               ("3.|empty", lambda g, items: g.startswith("3.") and items == 0), ("3.", lambda g, items: g.startswith("3.") and items > 0),
               ("kept", lambda g, items: g.startswith("Kept")), ("review: admin", lambda g, items: g.startswith("Review: admin")),
               ("review: empty", lambda g, items: g.startswith("Review: empty")), ("not yet", lambda g, items: g.startswith("Not yet"))]

CONTACT_COLUMNS = ["name", "email", "affiliation", "all_affiliations", "title", "department_or_major", "unit", "college",
                   "accounts", "account_count", "items", "feature_gb", "file_gb", "last_sign_in"]

SELECTION_DATES = {"created": "created", "modified": "modified", "viewed": "last_viewed"}

SELECTION_LIMIT = 50000

BACKUP_TESTS = ["found", "type", "owner", "sharing", "groups", "structure", "counts", "files", "dependencies", "usable", "unchanged"]
# the columns of each item's newest Lifeboat check that the backup page and the sweep's item lists use (#347: never all)
BACKUP_COLS = ["title", "item_type", "backup_year", "created", "modified", "item_owner", "access", "group_ids", "passed",
               "failed_tests", "warnings", "detail"] + BACKUP_TESTS
SWEEP_ITEM_COLS = ["title", "item_type", "item_owner", "created", "backup_year", "passed", "found", "failed_tests", "run_id",
                   "agol_url", "lifeboat_url"]

STUDENT_FIELDS = ["username", "dir_classification", "dir_classification_name", "dir_affiliation", "dir_major", "dir_major_name",
                  "dir_college", "major_department", "dir_department", "dir_degree_awarded", "entra_status", "entra_department", "classification",
                  "items", "feature_gb"]

LIST_PAGE = 100

LOGIN_PERIODS = [(90, "within 90 days"), (365, "90 days - 1 year"), (730, "1-2 years"), (10 ** 6, "over 2 years")]

VIEW_PERIODS = [(365, "within 1 year"), (730, "1-2 years"), (1825, "2-5 years"), (10 ** 6, "over 5 years")]


def r(x, n=3):
    """GB to 3 decimals (1 MB), so the page can show 0.01 GB (10 MB)."""
    return round(float(x or 0), n)


def q(name):
    return '"' + str(name).replace('"', '""') + '"'


def lit(value):
    return "'" + str(value).replace("'", "''") + "'"


def norm(v):
    """An account or email as the name tables key it: lower case, without AGOL's _suffix (as the builder's norm)."""
    return re.sub(r"(@[^@\s]+?)_[a-z0-9]+$", r"\1", (v or "").strip().lower())


SEARCH_PATH = "site, public"


def connect(name="agol site", **kw):
    """A read-only connection for the site, with the search path set (the PG* variables)."""
    import psycopg
    c = psycopg.connect("", autocommit=True, connect_timeout=5, application_name=name,
                        options=f"-c search_path={SEARCH_PATH.replace(' ', '')} -c default_transaction_read_only=on", **kw)
    return c


def plain(v):
    """A Postgres value as DuckDB gives it: numeric (Decimal) as int when whole, else float."""
    if isinstance(v, decimal.Decimal):
        return int(v) if v == v.to_integral_value() else float(v)
    return v


def fetch(c, sql, params=()):
    """Every row as a tuple. Parameters are always passed, so a literal % in sql is always written %%."""
    return [tuple(plain(v) for v in row) for row in c.execute(sql, list(params)).fetchall()]


def one(c, sql, params=()):
    found = fetch(c, sql, params)
    return found[0] if found else None


def rows(c, sql, params=()):
    cur = c.execute(sql, list(params))
    cols = [d.name for d in cur.description]
    return [dict(zip(cols, (plain(v) for v in row))) for row in cur.fetchall()]


def has(c, name):
    return one(c, "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema = ANY(%s) AND table_name = %s",
               [["site", "public"], name.lower()])[0] > 0


def columns_of(c, table):
    return {x for (x,) in fetch(c, "SELECT column_name FROM information_schema.columns WHERE table_schema = ANY(%s) "
                                   "AND table_name = %s", [["site", "public"], table.lower()])}


def newest(c, prefix):
    """The newest dated report table, e.g. organizationitems_2026_10_21."""
    prefix = prefix.lower()
    names = [t for (t,) in fetch(c, "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'")
             if re.fullmatch(re.escape(prefix) + r"\d{4}_\d{2}_\d{2}", t)]
    return max(names) if names else None


def as_date(expr):
    """TRY_CAST(text AS DATE): the date a text starts with, else NULL."""
    return f"(CASE WHEN {expr} ~ '^[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}' THEN CAST(left({expr}, 10) AS date) END)"


def latest_snapshot(c):
    """(as_of, run_id) of the newest snapshot: the latest run of the newest report date."""
    return one(c, "SELECT as_of, MAX(run_id) FROM snap_memberstatus "
                  "WHERE as_of = (SELECT MAX(as_of) FROM snap_memberstatus) GROUP BY as_of")


ITEMS_SQL = ('SELECT "item id" AS item_id, "title" AS title, "item type" AS item_type, "owner" AS owner, '
             'COALESCE("feature storage size", 0) / 1024.0 AS feature_gb, COALESCE("file storage size", 0) / 1024.0 AS file_gb, '
             'lower(trim(CAST("in recycle bin" AS text))) IN (\'yes\', \'true\', \'1\') AS in_bin FROM {items}')


def overview(c, named):
    """As the DuckDB queries.overview."""
    as_of, run_id = latest_snapshot(c)
    items_t, members_t = q(newest(c, "OrganizationItems_")), q(newest(c, "OrganizationMembers_"))
    snap = (f"(SELECT *, lower(trim(username)) AS key FROM snap_memberstatus "
            f"WHERE as_of = DATE '{as_of}' AND run_id = {lit(run_id)})")
    items = f"({ITEMS_SQL.format(items=items_t)})"

    t = one(c, f"SELECT COUNT(*), COUNT(*) FILTER (WHERE items > 0) FROM {snap} s")
    i = one(c, f"SELECT COUNT(*), SUM(feature_gb), SUM(file_gb) FROM {items} i WHERE NOT in_bin")
    total = {"accounts": t[0], "owners": t[1], "items": i[0], "feature_gb": r(i[1]), "file_gb": r(i[2])}

    cur = rows(c, f"""
        WITH m AS (SELECT s.classification = 'current' AS cur, s.login_type, s.items,
                          l.last_login >= CAST(%s AS timestamp) - INTERVAL '90 days' AS d90,
                          l.last_login >= CAST(%s AS timestamp) - INTERVAL '365 days' AS d365
                   FROM {snap} s LEFT JOIN (SELECT lower(trim(username)) AS key, "last login date" AS last_login FROM {members_t}) l USING (key))
        SELECT COUNT(*) AS members, COUNT(*) FILTER (WHERE cur) AS current, COUNT(*) FILTER (WHERE cur AND login_type = 'enterprise') AS netid,
               COUNT(*) FILTER (WHERE cur AND login_type = 'arcgis') AS arcgis, COUNT(*) FILTER (WHERE cur AND items > 0) AS owning,
               COUNT(*) FILTER (WHERE d90) AS d90, COUNT(*) FILTER (WHERE d90 AND cur) AS d90_current,
               COUNT(*) FILTER (WHERE d365) AS d365, COUNT(*) FILTER (WHERE d365 AND cur) AS d365_current,
               COUNT(*) FILTER (WHERE cur AND d365 IS NOT TRUE) AS current_idle_year FROM m""", [as_of, as_of])[0]

    trend = [{"as_of": str(x["as_of"]), "accounts": x["accounts"], "feature_gb": r(x["feature_gb"]), "file_gb": r(x["file_gb"]),
              "current_accounts": x["current_accounts"], "current_feature_gb": r(x["current_feature_gb"]),
              "departed_feature_gb": r(x["departed_feature_gb"])}
             for x in rows(c, """
        SELECT as_of, COUNT(*) AS accounts, SUM(feature_gb) AS feature_gb, SUM(file_gb) AS file_gb,
               COUNT(*) FILTER (WHERE status = 'current') AS current_accounts,
               COALESCE(SUM(feature_gb) FILTER (WHERE status = 'current'), 0) AS current_feature_gb,
               COALESCE(SUM(feature_gb) FILTER (WHERE status = 'departed'), 0) AS departed_feature_gb
        FROM snap_memberstatus s JOIN (SELECT as_of, MAX(run_id) AS run_id FROM snap_memberstatus GROUP BY as_of) m USING (as_of, run_id)
        GROUP BY as_of ORDER BY as_of""")]

    classes = [{**x, "feature_gb": r(x["feature_gb"]), "file_gb": r(x["file_gb"])} for x in rows(c, f"""
        SELECT classification, COUNT(*) AS accounts, COUNT(*) FILTER (WHERE items > 0) AS owners, CAST(SUM(items) AS bigint) AS items,
               SUM(feature_gb) AS feature_gb, SUM(file_gb) AS file_gb
        FROM {snap} s WHERE classification IS NOT NULL GROUP BY classification ORDER BY classification""")]

    removal = [] if not has(c, "SNAP_RemovalSummary") else [
        {**x, "feature_gb": r(x["feature_gb"]), "file_gb": r(x["file_gb"])} for x in rows(c, """
        SELECT "group", users, items, feature_gb, file_gb FROM snap_removalsummary WHERE run_id = %s ORDER BY "group" """, [run_id])]

    b = one(c, f"SELECT COUNT(*), SUM(feature_gb), SUM(file_gb), COUNT(DISTINCT lower(trim(owner))) FROM {items} i WHERE in_bin")
    binned = rows(c, f"""
        SELECT i.item_id, i.title, i.item_type, i.owner, COALESCE(s.unit, 'Unit unknown') AS unit, s.sub_unit, s.status, i.feature_gb, i.file_gb
        FROM {items} i LEFT JOIN {snap} s ON s.key = lower(trim(i.owner)) WHERE i.in_bin
        ORDER BY i.feature_gb DESC, i.item_id LIMIT 200""")
    recycle_bin = {"items": b[0], "feature_gb": r(b[1]), "file_gb": r(b[2]), "owners": b[3],
                   "list": [{"title": x["title"] if named else f'{x["item_type"]} #{n + 1}', "id": x["item_id"] if named else "",
                             "type": x["item_type"], "owner": x["owner"] if named else "", "unit": x["unit"],
                             "sub_unit": (x["sub_unit"] or "") if named or x["status"] == "current" else "",
                             "feature_gb": r(x["feature_gb"]), "file_gb": r(x["file_gb"])} for n, x in enumerate(binned)]}

    return {"edition": "full" if named else "published", "as_of": str(as_of), "run_id": run_id,
            "limits": {"feature_gb": FEATURE_LIMIT_GB, "accounts": ACCOUNT_LIMIT}, "total": total, "current_accounts": cur,
            "trend": trend, "classes": classes, "removal": removal, "recycle_bin": recycle_bin}


def account(c, named, key):
    """As the DuckDB queries.account."""
    if not named or not has(c, "DASH_Account"):
        return None
    key = (key or "").strip().lower()
    found = rows(c, "SELECT * FROM dash_account WHERE key = %s", [key])
    if not found:
        return None
    a = found[0]
    items = [[x[k] for k in ITEM_COLUMNS] for x in rows(c, "SELECT * FROM dash_accountitems WHERE key = %s ORDER BY n", [key])]
    others = rows(c, "SELECT * FROM dash_account WHERE person = %s AND key <> %s ORDER BY feature_gb DESC, key",
                  [a["person"], key]) if a["person"] else []
    groups = [[g["group_id"], g["name"], bool(g["current_group"]), str(g["first_seen"] or ""), str(g["last_seen"] or ""), bool(g["held_now"])]
              for g in rows(c, """SELECT m.group_id, g.name, COALESCE(g.current_group, false) AS current_group, m.first_seen, m.last_seen, m.held_now
                                  FROM entra_membership m LEFT JOIN entra_group g USING (group_id) WHERE m.key = %s
                                  ORDER BY m.held_now DESC, current_group DESC, g.name IS NULL, lower(g.name), m.group_id""", [key])] \
        if has(c, "ENTRA_Membership") else None
    details = [[d["field"], d["value"], str(d["firstseen"]), str(d["lastseen"])] for d in rows(c, """SELECT field, value, firstseen, lastseen
        FROM hist_entrauserdetails WHERE username = %s ORDER BY field, lastseen DESC, firstseen DESC""", [key])] \
        if has(c, "HIST_EntraUserDetails") else None
    ledger = None
    if has(c, "DELETE_Action") and has(c, "DELETE_Set"):
        op = "COALESCE(s.operation, 'delete')" if "operation" in columns_of(c, "DELETE_Set") else "'delete'"
        ledger = [{k: (str(v)[:16] if k == "at" else v) for k, v in x.items()} for x in rows(c, f"""
            SELECT a.set_id, {op} AS operation, s.reason_code, s.reason_text, a.run_id, a.phase, MIN(a.acted_at) AS "at", a.result,
                   COUNT(*) FILTER (WHERE a.target_kind = 'item') AS items, bool_or(a.target_kind = 'account') AS account
            FROM delete_action a JOIN delete_set s USING (set_id)
            WHERE a.phase IN ('live', 'deprecate', 'undo') AND (lower(a.owner) = %s OR lower(a.target_id) = %s)
            GROUP BY 1, 2, 3, 4, 5, 6, 8 ORDER BY "at" DESC""", [key, key])]
    return {"key": key, "account": {k: v for k, v in a.items() if k != "key"}, "items": items, "entra_groups": groups,
            "entra_details": details, "ledger": ledger,
            "others": [[o["key"], {k: v for k, v in o.items() if k != "key"}] for o in others],
            **lookups(c, [a["user"], a["supervisor"], *(o["user"] for o in others), *(x[0] for x in items)])}


_LIFEBOAT = {"key": None, "flags": {}}


def lifeboat_flags(c, ids):
    """As the DuckDB queries.lifeboat_flags: site.lifeboat_latest read whole once per build, and kept."""
    if not has(c, "LIFEBOAT_Latest"):
        return {}
    key = one(c, "SELECT COUNT(*), MAX(checked_at) FROM lifeboat_latest")
    if key != _LIFEBOAT["key"]:
        sub = "CASE WHEN owner_substituted THEN lifeboat_owner ELSE '' END" if "owner_substituted" in columns_of(c, "LIFEBOAT_Latest") else "''"
        _LIFEBOAT["flags"] = {i: [s_, str(d)[:10], o_] for i, s_, d, o_ in fetch(c, f"SELECT item_id, state, checked_at, {sub} FROM lifeboat_latest")}
        _LIFEBOAT["key"] = key
    return {i: _LIFEBOAT["flags"][i] for i in ids if i in _LIFEBOAT["flags"]}


_HELD = {"key": None, "held": {}}


def held_flags(c, ids):
    """As the DuckDB queries.held_flags."""
    if not has(c, "ENTRA_Membership"):
        return {}
    key = one(c, "SELECT COUNT(*), MAX(last_seen) FROM entra_membership")
    if key != _HELD["key"]:
        by = {}
        from entra_hold import held_accounts   # one rule, the same SQL on DuckDB and Postgres
        for k, why in held_accounts(c).items():
            by.setdefault(norm(k), {})[k] = why
        _HELD["held"], _HELD["key"] = by, key
    return {k: why for i in ids for k, why in _HELD["held"].get(i, {}).items()}


def lookups(c, ids):
    """As the DuckDB queries.lookups: the small tables read whole and picked here."""
    ids = {norm(x) for x in ids if x}
    item_ids = {x for x in ids if ITEM_ID_RE.match(x)}
    pick = lambda table, col: {k: v for k, v in fetch(c, f"SELECT key, {col} FROM {table}") if k in ids}
    person_of = {k: (p, n) for k, p, n in fetch(c, "SELECT key, person, accounts FROM dash_personof") if k in ids}
    places = {}
    joined = "joined" if "joined" in columns_of(c, "DASH_Account") else "''"
    for k, unit, sub, login, since in fetch(c, f"SELECT key, unit, sub_unit, last_login, {joined} FROM dash_account"):
        k = norm(k)
        if k in ids and (k not in places or (sub and not places[k][1])):
            places[k] = [unit or "", sub or "", login or "", since or ""]
    return {"names": pick("dash_names", "name"), "accounts": pick("dash_arcgislogins", "email"),
            "person_of": {k: p for k, (p, _) in person_of.items()}, "person_n": {p: n for p, n in person_of.values()},
            "places": places, "lifeboat": lifeboat_flags(c, item_ids), "held": held_flags(c, ids)}


def lookups_in(c, text):
    return lookups(c, re.findall(r"[a-z0-9._%+-]+@[a-z0-9._-]+|[a-z0-9._-]{3,}", text.lower()))


def stored_view(c, named, view):
    edition = "full" if named else "published"
    found = one(c, "SELECT data FROM dash_viewdata WHERE edition = %s AND view = %s", [edition, view]) if has(c, "DASH_ViewData") else None
    if not found:
        return None
    return {"edition": edition, view: json.loads(found[0]), **(lookups_in(c, found[0]) if named else {})}


def history(c, named):
    return stored_view(c, named, "history")


def people(c, named):
    return stored_view(c, named, "people")


def runs(c):
    text = lambda v: "" if v is None else str(v)
    return [{"run_id": r_, "kind": k, "status": s, "started_at": text(a), "finished_at": text(f)} for r_, k, s, a, f in fetch(
        c, "SELECT run_id, kind, status, started_at, finished_at FROM runs ORDER BY started_at DESC LIMIT 25")]


def base(c, named):
    found = stored_view(c, named, "base")
    if found and has(c, "RUNS"):
        found["base"]["runs"] = runs(c)
    return found


def review(c, named):
    return stored_view(c, named, "review")


def scope(c, named, key):
    edition = "full" if named else "published"
    found = one(c, "SELECT data FROM dash_scope WHERE edition = %s AND key = %s", [edition, key]) if has(c, "DASH_Scope") else None
    if not found:
        return None
    return {"edition": edition, "scope": json.loads(found[0]), **(lookups_in(c, found[0]) if named else {})}


def group(c, named, key):
    if not named or not has(c, "DASH_GroupList"):
        return None
    label = key
    low = (label or "").lower()
    rule = next((f for prefix, f in GROUP_RULES if low.startswith(prefix.split("|")[0]) and ("|" not in prefix or prefix.split("|")[1] in low)), None)
    if rule is None:
        return None
    found = [x for x in rows(c, 'SELECT * FROM dash_grouplist ORDER BY feature_gb DESC, items DESC, "user"') if rule(x["rgroup"] or "", x["items"])]
    return {"edition": "full", "group": label, "rows": found, **lookups(c, [x["user"] for x in found] + [x["supervisor"] for x in found])}


def search(c, named, q_, limit=25):
    q_ = (q_ or "").strip().lower()
    if not named or len(q_) < 2 or not has(c, "DASH_Account"):
        return None
    names = dict(fetch(c, "SELECT key, name FROM dash_names"))
    found = []
    for k, user, email, person, login, cls, proj, unit, sub, last, items, fgb in fetch(
            c, 'SELECT key, "user", email, person, login, classification, projected, unit, sub_unit, last_login, items, feature_gb FROM dash_account'):
        name = names.get(norm(k)) or names.get(norm(email)) or ""
        fields = [x.lower() for x in (name, user or "", email or "", person or "") if x]
        if not any(q_ in f_ for f_ in fields):
            continue
        rank = 0 if any(f_ == q_ for f_ in fields) else 1 if any(f_.startswith(q_) or any(w.startswith(q_) for w in f_.split()) for f_ in fields) else 2
        found.append((rank, -(fgb or 0), {"key": k, "user": user, "name": name, "email": email or "", "login": login, "classification": cls,
                                          "projected": proj, "unit": unit, "sub_unit": sub or "", "last_login": last or "", "items": items,
                                          "feature_gb": r(fgb)}))
    found.sort(key=lambda x: (x[0], x[1]))
    return {"edition": "full", "q": q_, "count": len(found), "people": [x[2] for x in found[:limit]]}


def contacts(c, named, affiliations=(), owners=False):
    if not named or not has(c, "DASH_Contact"):
        return None
    where, params = ["1=1"], []
    if affiliations:
        where.append("affiliation = ANY(%s)")
        params.append(list(affiliations))
    if owners:
        where.append("items > 0")
    cols = ", ".join(f'"{c_}"' for c_ in CONTACT_COLUMNS)
    rows_ = fetch(c, f"SELECT {cols} FROM dash_contact WHERE {' AND '.join(where)} ORDER BY affiliation, name, email", params)
    summary = fetch(c, "SELECT affiliation, COUNT(*), COUNT(*) FILTER (WHERE items > 0) FROM dash_contact GROUP BY 1 ORDER BY 2 DESC")
    return {"columns": CONTACT_COLUMNS, "rows": rows_, "summary": [{"affiliation": a or "", "people": p_, "owners": o_} for a, p_, o_ in summary]}


def year_of(expr):
    return f"CAST(extract(year FROM {expr}) AS integer)"


def selection(c, named, date="created", year_from=None, year_to=None, tiers=(), never=False):
    if not named or not has(c, "DASH_Item"):
        return None
    col = SELECTION_DATES.get(date)
    if not col:
        return None
    lo, hi = one(c, f"SELECT MIN({year_of(col)}), MAX({year_of(col)}) FROM dash_item")
    year_from, year_to = int(year_from or lo), int(year_to or hi)
    period = f"(({year_of('i.' + col)} BETWEEN {year_from} AND {year_to})" + (f" OR i.{col} IS NULL)" if never and col == "last_viewed" else ")")
    summary = [{"tier": tr or "", "layers": n_, "people": p_, "feature_gb": r(f_), "file_gb": r(fi_)} for tr, n_, p_, f_, fi_ in fetch(
        c, f"SELECT tier, COUNT(*), COUNT(DISTINCT key), SUM(feature_gb), SUM(file_gb) FROM dash_item i WHERE {period} GROUP BY tier ORDER BY tier")]
    out = {"edition": "full", "date": date, "from": year_from, "to": year_to, "never": bool(never and col == "last_viewed"),
           "years": [lo, hi], "tiers": summary, "people": [], "too_many": False, "limit": SELECTION_LIMIT}
    tiers = [x for x in tiers if x]
    if not tiers:
        return out
    chosen = sum(s["layers"] for s in summary if s["tier"] in tiers)
    if chosen > SELECTION_LIMIT:
        out["too_many"] = True
        return out
    rows_ = fetch(c, f"""
        SELECT i.key, i.item_id, i.title, i.item_type, i.created, i.modified, i.last_viewed, i.feature_gb, i.file_gb, i.share, i.tier,
               a."user", a.email, a.login, a.classification, a.projected, a.unit, a.sub_unit, a.supervisor, a.protected
        FROM dash_item i JOIN dash_account a ON a.key = i.key
        WHERE {period} AND i.tier = ANY(%s) ORDER BY i.key, i.feature_gb DESC""", [tiers])
    people_ = {}
    text = lambda v: "" if v is None else str(v)
    for (k, iid, title, typ, cr, mo, vw, fg, fi, share, tier, user, email, login, cls, proj, unit, sub, supv, prot) in rows_:
        p_ = people_.setdefault(k, {"key": k, "user": user, "email": email or "", "login": login, "classification": cls, "projected": proj,
                                    "protected": prot or "",
                                    "tier": tier, "unit": unit, "sub_unit": sub or "", "supervisor": supv or "", "feature_gb": 0.0, "file_gb": 0.0, "items": []})
        p_["items"].append([iid, title, typ, text(cr), text(mo), text(vw), r(fg), r(fi), share or ""])
        p_["feature_gb"] += fg or 0
        p_["file_gb"] += fi or 0
    out["people"] = sorted(({**p_, "feature_gb": r(p_["feature_gb"]), "file_gb": r(p_["file_gb"])} for p_ in people_.values()),
                           key=lambda p_: -(p_["feature_gb"] + p_["file_gb"]))
    out.update(lookups(c, [p_["user"] for p_ in out["people"]] + [p_["supervisor"] for p_ in out["people"]]
                       + [x[0] for p_ in out["people"] for x in p_["items"]]))
    return out


def both(c, table, key, newest, cols=None):
    """A table of the Lifeboat check as the sweep pages read it (Dan, 8 December 2026, D-0183: "1A"): the sweep's own
    rows (schema sweep, copied every 5 minutes) with the job database's (public: what the hand-over took in, and the
    workstation's checks), one row per key, the newest. Over the columns both have; only public's while the sweep's
    are not in Postgres. The delete checks never read this: they read public, through the hand-over.

    cols: only these columns (and the key's and newest's), never every one. Kubernetes-config#347, 21 December 2026:
    with every column, the evidence JSON included, the backup page sorted 2 x 323 MB of rows on each request, took over
    80 s and once took the site past its memory limit. A column a table does not have yet is given as NULL."""
    cols_pub = [x for (x,) in fetch(c, "SELECT column_name FROM information_schema.columns WHERE table_schema = 'public' "
                                       "AND table_name = %s ORDER BY ordinal_position", [table])]
    mine = {x for (x,) in fetch(c, "SELECT column_name FROM information_schema.columns WHERE table_schema = 'sweep' "
                                   "AND table_name = %s", [table])}
    if cols is None:
        want = cols_pub
    else:
        base = re.sub(r"^lower\((\w+)\)$", r"\1", key)
        want = list(dict.fromkeys([base, newest.strip('"')] + list(cols)))
    avail = set(cols_pub) & mine if mine else set(cols_pub)
    sel = ", ".join(q(x) if x in avail else f"NULL AS {q(x)}" for x in want)
    if not mine:
        return f"(SELECT DISTINCT ON ({key}) {sel} FROM public.{table} ORDER BY {key}, {newest} DESC)"
    return (f"(SELECT DISTINCT ON ({key}) * FROM (SELECT {sel} FROM sweep.{table} UNION ALL SELECT {sel} FROM public.{table}) u "
            f"ORDER BY {key}, {newest} DESC)")


def latest_check(c, cols):
    """Each item's newest Lifeboat check (DuckDB: QUALIFY ROW_NUMBER() OVER (PARTITION BY item_id ORDER BY checked_at
    DESC) = 1), from the sweep's rows and the job database's (both()), with only the columns given."""
    return both(c, "lifeboat_check", "item_id", "checked_at", cols)


def all_runs(c):
    """Every Lifeboat check run, the sweep's and the job database's, once each (both())."""
    return both(c, "lifeboat_runs", "run_id", '"at"')


def backup(c, named):
    """As the DuckDB queries.backup. Kubernetes-config#347 (21 December 2026): only the restored years' newest checks
    are read whole, and only the columns the page shows; the coverage by year and what each item uses are worked out
    in SQL over every item. It used to read every column of every item's newest check (the evidence too), over 80 s."""
    if not named or not has(c, "LIFEBOAT_Check"):
        return None
    years = {}
    if has(c, "LIFEBOAT_RestoredYears"):
        years = {y: [o, w] for y, o, w in fetch(c, "SELECT year, restored_on, said_by FROM lifeboat_restoredyears "
                                                   "WHERE exported_at = (SELECT MAX(exported_at) FROM lifeboat_restoredyears)")}
    checks = rows(c, f"SELECT * FROM {latest_check(c, BACKUP_COLS)} l WHERE backup_year = ANY(%s) ORDER BY backup_year, title, item_id",
                  [list(years)]) if years else []
    groups = {}
    if has(c, "AGOL_Group"):
        for g in rows(c, "SELECT DISTINCT ON (group_id) * FROM agol_group ORDER BY group_id, read_at DESC"):
            groups[g["group_id"]] = {**g, "members": json.loads(g["members"] or "null") or []}
    acct = {}
    if has(c, "DASH_Account"):
        for k, cls, proj, prot, supv in fetch(c, "SELECT key, classification, projected, protected, supervisor FROM dash_account"):
            acct[norm(k)] = {"classification": cls, "projected": proj, "protected": prot or "", "supervisor": supv or ""}
    status = lambda u: acct.get(norm(u), {}).get("classification") or "not a member"
    sizes = {}
    if has(c, "DASH_Item") and checks:
        ids = [x["item_id"] for x in checks]
        for iid, fg, fi, vw in fetch(c, "SELECT item_id, feature_gb, file_gb, last_viewed FROM dash_item WHERE item_id = ANY(%s)", [ids]):
            sizes[iid] = [r(fg), r(fi), "" if vw is None else str(vw)]
    titles = {x["item_id"]: x["title"] for x in checks}
    items_t = newest(c, "OrganizationItems_")
    # what every checked item uses (detail.depends_on), any year: only the rows that name one
    deps = {iid: (json.loads(d) if d else []) for iid, d in fetch(c, f"""SELECT item_id, CAST(detail::json -> 'depends_on' AS text)
        FROM {latest_check(c, ["detail"])} l WHERE detail LIKE '%%depends_on%%'""")}
    deps = {k: v for k, v in deps.items() if v}
    for x in checks:
        deps.setdefault(x["item_id"], [])
    shown = set(titles)
    wanted = sorted({d for i, ds in deps.items() for d in ds if i in shown} | {i for i, ds in deps.items() if set(ds) & shown})
    wanted = [w for w in wanted if w not in titles]
    if items_t and wanted:
        titles.update(dict(fetch(c, f'SELECT "item id", "title" FROM {q(items_t)} WHERE "item id" = ANY(%s)', [wanted])))
    used_by = {}
    for iid, ds in deps.items():
        for d in ds:
            used_by.setdefault(d, []).append(iid)
    coverage = {}
    if items_t:
        created_year = year_of('CAST("date created" AS timestamp)')
        for y, n_ in fetch(c, f"SELECT {created_year}, COUNT(*) FROM {q(items_t)} GROUP BY 1"):
            if y is not None:
                coverage[int(y)] = {"year": int(y), "items": n_, "checked": 0, "passed": 0, "failed": 0, "not_in_lifeboat": 0, "last": ""}
    for y, n_, ok, gone, bad, last in fetch(c, f"""SELECT backup_year, COUNT(*), COUNT(*) FILTER (WHERE passed),
            COUNT(*) FILTER (WHERE NOT COALESCE(passed, false) AND found = false),
            COUNT(*) FILTER (WHERE NOT COALESCE(passed, false) AND found IS DISTINCT FROM false), MAX(checked_at)
            FROM {latest_check(c, ["backup_year", "passed", "found"])} l WHERE backup_year IS NOT NULL GROUP BY 1"""):
        y = int(y)
        v = coverage.setdefault(y, {"year": y, "items": 0, "checked": 0, "passed": 0, "failed": 0, "not_in_lifeboat": 0, "last": ""})
        v.update(checked=n_, passed=ok, not_in_lifeboat=gone, failed=bad, last=str(last or ""))
    for v in coverage.values():
        v["restored"] = v["year"] in years
    out, people_ = [], set()
    for x in checks:
        if x["backup_year"] not in years:
            continue
        detail = json.loads(x["detail"] or "{}")
        gids = json.loads(x["group_ids"]) if x.get("group_ids") else []
        glist = []
        for gid in gids:
            g = groups.get(gid) or {}
            members = [[m, status(m)] for m in g.get("members", [])]
            people_.update(m for m, _ in members)
            glist.append({"id": gid, "title": g.get("title") or gid, "owner": g.get("owner") or "", "access": g.get("access") or "",
                          "members": members, "current": sum(1 for _, s_ in members if s_ == "current")})
        owner = x["item_owner"] or ""
        people_.add(owner)
        o = acct.get(norm(owner), {})
        if o.get("supervisor"):
            people_.add(o["supervisor"])
        current_users = (["the owner"] if status(owner) == "current" else []) \
            + ([f"everyone in the organization ({x['access']})"] if x.get("access") in ("org", "public") else []) \
            + [f"{g['current']} current member{'s' if g['current'] != 1 else ''} of {g['title']}" for g in glist if g["current"]]
        if not x["passed"]:
            standing = "backup failed"
        elif x["backup_year"] not in years:
            standing = "year not restored"
        elif current_users or not x.get("access"):
            standing = "in use"
        else:
            standing = "no current users"
        out.append({"item_id": x["item_id"], "title": x["title"], "item_type": x["item_type"], "year": x["backup_year"],
                    "created": str(x["created"] or ""), "modified": str(x["modified"] or ""), "checked_at": str(x["checked_at"] or ""),
                    "owner": owner, "owner_status": status(owner), "owner_projected": o.get("projected") or "",
                    "owner_protected": o.get("protected") or "", "supervisor": o.get("supervisor") or "",
                    "access": x.get("access") or "", "groups": glist, "current_users": current_users,
                    "tests": {t: x.get(t) for t in BACKUP_TESTS}, "passed": bool(x["passed"]), "failed_tests": x["failed_tests"] or "",
                    "detail": {k: v for k, v in detail.items() if k != "depends_on"},
                    "warnings": [w for w in (x["warnings"] or "").split("; ") if w],
                    "depends_on": [[d, titles.get(d, "")] for d in deps[x["item_id"]]],
                    "used_by": [[u, titles.get(u, "")] for u in used_by.get(x["item_id"], [])],
                    "size": sizes.get(x["item_id"], [0, 0, ""]), "standing": standing})
    runs_ = rows(c, f'SELECT run_id, "at", from_year, to_year, items, passed, seconds FROM {all_runs(c)} r ORDER BY "at" DESC LIMIT 1') \
        if has(c, "LIFEBOAT_Runs") else []
    return {"edition": "full", "items": out, "coverage": sorted(coverage.values(), key=lambda v: v["year"]),
            "restored_years": {str(k): v for k, v in years.items()},
            "last_run": {k: str(v) for k, v in runs_[0].items()} if runs_ else None,
            **lookups(c, list(people_) + [x["item_id"] for x in out] + [d for x in out for d, _ in x["depends_on"] + x["used_by"]])}


# each capture day's members: the last run of each day (DuckDB: a temp view with QUALIFY)
STU_DAYS = """(SELECT * FROM (SELECT s.*, MAX(s.run_id) OVER (PARTITION BY s.captured_on) AS last_run_of_day
                             FROM (SELECT s.*, to_date(left(s.run_id, 8), 'YYYYMMDD') AS captured_on FROM snap_memberstatus s
                                   WHERE s.dir_found IS NOT NULL) s) d WHERE run_id = last_run_of_day)"""


def students(c, named):
    """As the DuckDB queries.students."""
    have = columns_of(c, "SNAP_MemberStatus")
    if not named or "dir_found" not in have:
        return None
    days = [{"day": str(d["day"]), "members": d["members"], "students": d["students"], "found": d["found"]} for d in rows(c, f"""
        SELECT captured_on AS day, COUNT(*) AS members, COUNT(*) FILTER (WHERE COALESCE(dir_classification, '') <> '') AS students,
               COUNT(*) FILTER (WHERE dir_found = 'found') AS found
        FROM {STU_DAYS} d GROUP BY captured_on ORDER BY captured_on""")]
    latest = days[-1]["day"] if days else None
    changes = [{k: (str(v) if k in ("changed_after", "changed_by") else v) for k, v in x.items() if k != "run_id"}
               for x in rows(c, "SELECT * FROM student_changes ORDER BY changed_by DESC, username")] if has(c, "STUDENT_CHANGES") else []
    fields = [f if f in have else f"'' AS {f}" for f in STUDENT_FIELDS]
    current = rows(c, f"SELECT {', '.join(fields)} FROM {STU_DAYS} d WHERE captured_on = CAST(%s AS date) "
                      "AND COALESCE(dir_classification, '') <> '' ORDER BY dir_college, dir_major, username", [latest]) if latest else []
    for x in current:
        x["feature_gb"] = r(x["feature_gb"])
    return {"edition": "full", "days": days, "latest": latest, "changes": changes, "students": current,
            **lookups(c, [x["username"] for x in changes])}


ACCOUNT_SORTS = {"feature_gb": "feature_gb", "user": 'lower("user")', "name": "lower(name)", "classification": "classification",
                 "login": "login", "role": "role", "unit": "unit", "sub_unit": "sub_unit", "last_login": as_date("last_login"),
                 "joined": as_date("joined"), "items": "items", "file_gb": "file_gb", "groups_owned": "groups_owned",
                 "projected": "projected", "group": '"group"', "lb_share": "lb_share", "lb_backed": "lb_backed",
                 "lb_not_ready": "lb_not_ready", "lb_backed_gb": "lb_backed_gb"}
ACCOUNT_LIFEBOAT = {"every item backed up": "b.lb_items > 0 AND b.lb_backed = b.lb_items",
                    "some backed up": "b.lb_backed > 0 AND b.lb_backed < b.lb_items",
                    "none backed up": "b.lb_items > 0 AND COALESCE(b.lb_backed, 0) = 0", "no items": "COALESCE(b.lb_items, 0) = 0"}
ITEM_SORTS = {"feature_gb": "feature_gb", "title": "lower(title)", "item_type": "item_type", "owner": "lower(owner)",
              "owner_status": "owner_status", "created": "created", "modified": "modified", "last_viewed": "last_viewed",
              "file_gb": "file_gb", "share": "share", "tier": "tier", "lifeboat": "lifeboat"}


def _period(expr, as_of, edges, never):
    """As the DuckDB queries._period: date - date is a number of days in Postgres."""
    days = f"(DATE '{as_of}' - {expr})"
    whens = " ".join(f"WHEN {days} <= {limit} THEN '{label}'" for limit, label in edges[:-1])
    return f"CASE WHEN {expr} IS NULL THEN '{never}' {whens} ELSE '{edges[-1][1]}' END"


def _listing(c, base_, params, sorts, sort, desc, offset, csv_out, tie):
    order = sorts.get(sort) or next(iter(sorts.values()))
    sql = f"SELECT * FROM ({base_}) x ORDER BY {order} {'DESC' if desc else 'ASC'} NULLS LAST, {tie}"
    total = one(c, f"SELECT COUNT(*) FROM ({base_}) x", params)[0]
    if not csv_out:
        sql += f" LIMIT {LIST_PAGE} OFFSET {max(0, int(offset or 0))}"
    return total, rows(c, sql, params)


def _facet(c, table, col):
    return [x for (x,) in fetch(c, f"SELECT DISTINCT {col} FROM {table.lower()} WHERE {col} IS NOT NULL ORDER BY 1")]


def account_list(c, named, q="", classification="", login="", signin="", role="", owns="", projected="", lifeboat="",
                 sort="feature_gb", desc=True, offset=0, csv_out=False, egroup="", egroup_state="", groups=""):
    """As the DuckDB queries.account_list."""
    if not named or not has(c, "DASH_Account"):
        return None
    as_of = latest_snapshot(c)[0]
    last = as_date("a.last_login")
    period = _period(last, as_of, LOGIN_PERIODS, "never logged in")
    where, params = ["TRUE"], []
    if q:
        where.append('(lower(a."user") LIKE %s OR lower(COALESCE(a.email, \'\')) LIKE %s OR lower(COALESCE(a.person, \'\')) LIKE %s '
                     "OR lower(COALESCE(n.name, '')) LIKE %s)")
        params += [f"%{q.lower()}%"] * 4
    for col, v in (("a.classification", classification), ("a.login", login), ("a.role", role), ("a.projected", projected)):
        if v:
            where.append(f"{col} = %s")
            params.append(v)
    if signin.isdigit():
        where.append(f"{year_of(last)} = %s")
        params.append(int(signin))
    elif signin:
        where.append(f"({period}) = %s")
        params.append(signin)
    if owns in ("yes", "no"):
        where.append("COALESCE(a.items, 0) > 0" if owns == "yes" else "COALESCE(a.items, 0) = 0")
    if groups in ("yes", "no"):
        where.append("COALESCE(a.groups_owned, 0) > 0" if groups == "yes" else "COALESCE(a.groups_owned, 0) = 0")
    if lifeboat in ACCOUNT_LIFEBOAT:
        where.append(ACCOUNT_LIFEBOAT[lifeboat])
    if egroup and has(c, "ENTRA_Membership"):
        where.append(f"a.key IN (SELECT key FROM entra_membership WHERE group_id = %s AND {'NOT ' if egroup_state == 'lost' else ''}held_now)")
        params.append(egroup.strip().lower())
    lb = has(c, "LIFEBOAT_Latest")
    confirmed = "l.state = 'confirmed'" if lb else "FALSE"
    lb_join = "LEFT JOIN lifeboat_latest l ON l.item_id = i.item_id" if lb else ""
    names = "dash_names" if has(c, "DASH_Names") else "(SELECT NULL::text AS key, NULL::text AS name)"
    base_ = (f"""SELECT a.key, a."user", n.name, a.email, a.login, a.role, a.classification, a.unit, a.sub_unit, a.person, a.last_login,
                        ({period}) AS signin_period, a.joined, a.items, a.feature_gb, a.file_gb, a.groups_owned, a.projected,
                        a."group", a.supervisor, a.protected,
                        COALESCE(b.lb_items, 0) AS lb_items, COALESCE(b.lb_backed, 0) AS lb_backed,
                        COALESCE(b.lb_items, 0) - COALESCE(b.lb_backed, 0) AS lb_not_ready,
                        COALESCE(b.lb_backed_gb, 0) AS lb_backed_gb,
                        CASE WHEN b.lb_items > 0 THEN CAST(b.lb_backed AS float8) / b.lb_items END AS lb_share
                 FROM dash_account a
                 LEFT JOIN {names} n ON n.key = a.key
                 LEFT JOIN (SELECT i.key, COUNT(*) AS lb_items, COUNT(*) FILTER (WHERE {confirmed}) AS lb_backed,
                                   COALESCE(SUM(i.feature_gb) FILTER (WHERE {confirmed}), 0) AS lb_backed_gb
                            FROM dash_item i {lb_join} GROUP BY i.key) b ON b.key = a.key
                 WHERE {' AND '.join(where)}""")
    total, found = _listing(c, base_, params, ACCOUNT_SORTS, sort, desc, offset, csv_out, "key")
    for x in found:
        x["feature_gb"], x["file_gb"], x["lb_backed_gb"] = r(x["feature_gb"] or 0), r(x["file_gb"] or 0), r(x["lb_backed_gb"])
        x["lb_share"] = None if x["lb_share"] is None else round(float(x["lb_share"]), 3)
    years = [str(y) for (y,) in fetch(c, f"SELECT DISTINCT y FROM (SELECT {year_of(as_date('last_login'))} AS y FROM dash_account) x "
                                         "WHERE y IS NOT NULL ORDER BY y DESC")]
    out = {"edition": "full", "as_of": str(as_of), "total": total, "offset": int(offset or 0), "page": LIST_PAGE, "rows": found,
           "facets": {"lifeboat": list(ACCOUNT_LIFEBOAT), "role": _facet(c, "DASH_Account", "role"),
                      "classification": _facet(c, "DASH_Account", "classification"),
                      "projected": _facet(c, "DASH_Account", "projected"), "login": _facet(c, "DASH_Account", "login"),
                      "signin": [l_ for _, l_ in LOGIN_PERIODS] + ["never logged in"] + years,
                      "owns": ["yes", "no"], "groups": ["yes", "no"]}}
    if not csv_out:
        out.update(lookups(c, [x["user"] for x in found] + [x["supervisor"] for x in found]))
    return out


def item_list(c, named, q="", item_type="", owner_status="", viewed="", share="", tier="", lifeboat="",
              sort="feature_gb", desc=True, offset=0, csv_out=False):
    """As the DuckDB queries.item_list."""
    if not named or not has(c, "DASH_Item"):
        return None
    as_of = latest_snapshot(c)[0]
    period = _period("i.last_viewed", as_of, VIEW_PERIODS, "never viewed")
    lb = has(c, "LIFEBOAT_Latest")
    lb_join = "LEFT JOIN lifeboat_latest l ON l.item_id = i.item_id" if lb else ""
    lb_state = "COALESCE(l.state, 'not checked')" if lb else "'not checked'"
    lb_sub = "CASE WHEN l.owner_substituted THEN l.lifeboat_owner END" if lb and "owner_substituted" in columns_of(c, "LIFEBOAT_Latest") else "NULL::text"
    where, params = ["TRUE"], []
    if q:
        where.append("(lower(i.title) LIKE %s OR lower(i.owner) LIKE %s OR i.item_id = %s)")
        params += [f"%{q.lower()}%", f"%{q.lower()}%", q.strip().lower()]
    for col, v in (("i.item_type", item_type), ("a.classification", owner_status), ("i.share", share), ("i.tier", tier)):
        if v:
            where.append(f"{col} = %s")
            params.append(v)
    if viewed:
        where.append(f"({period}) = %s")
        params.append(viewed)
    if lifeboat == "owner substituted":
        where.append(f"{lb_sub} IS NOT NULL")
    elif lifeboat:
        where.append(f"{lb_state} = %s")
        params.append(lifeboat)
    base_ = (f"""SELECT i.item_id, i.title, i.item_type, i.owner, a.classification AS owner_status, i.created, i.modified, i.last_viewed,
                        ({period}) AS viewed_period, i.feature_gb, i.file_gb, i.share, i.tier, {lb_state} AS lifeboat,
                        {"CAST(l.checked_at AS date)" if lb else "NULL::date"} AS lifeboat_checked, {lb_sub} AS lifeboat_held_by
                 FROM dash_item i LEFT JOIN dash_account a ON a.key = i.key {lb_join}
                 WHERE {' AND '.join(where)}""")
    total, found = _listing(c, base_, params, ITEM_SORTS, sort, desc, offset, csv_out, "item_id")
    for x in found:
        x["feature_gb"], x["file_gb"] = r(x["feature_gb"] or 0), r(x["file_gb"] or 0)
        for k in ("created", "modified", "last_viewed", "lifeboat_checked"):
            x[k] = "" if x[k] is None else str(x[k])
    out = {"edition": "full", "as_of": str(as_of), "total": total, "offset": int(offset or 0), "page": LIST_PAGE, "rows": found,
           "facets": {"item_type": _facet(c, "DASH_Item", "item_type"), "share": _facet(c, "DASH_Item", "share"),
                      "tier": _facet(c, "DASH_Item", "tier"), "owner_status": _facet(c, "DASH_Account", "classification"),
                      "viewed": [l_ for _, l_ in VIEW_PERIODS] + ["never viewed"],
                      "lifeboat": ["confirmed", "owner substituted", "failed", "missing", "not checked"]}}
    if not csv_out:
        out.update(lookups(c, [x["owner"] for x in found] + [x["item_id"] for x in found]))
    return out


GROUP_SORTS = {"members_now": "members_now", "current_group": "current_group", "name": "lower(COALESCE(name, group_id))", "current_now": "current_now",
               "not_current_now": "not_current_now", "lost": "lost", "last_lost": "last_lost", "first_seen": "first_seen",
               "not_current_share": "not_current_share"}


def entra_group_list(c, named, q="", current="", named_only="", sort="members_now", desc=True, offset=0, csv_out=False):
    """As the DuckDB queries.entra_group_list."""
    if not named or not has(c, "ENTRA_Group"):
        return None
    where, params = ["TRUE"], []
    if q:
        where.append("(lower(COALESCE(name, '')) LIKE %s OR group_id LIKE %s)")
        params += [f"%{q.lower()}%"] * 2
    if current in ("yes", "no"):
        where.append("current_group" if current == "yes" else "NOT current_group")
    if named_only in ("yes", "no"):
        where.append("name IS NOT NULL" if named_only == "yes" else "name IS NULL")
    base_ = f"""SELECT *, CASE WHEN members_now > 0 THEN CAST(not_current_now AS float8) / members_now END AS not_current_share
                FROM entra_group WHERE {' AND '.join(where)}"""
    total, found = _listing(c, base_, params, GROUP_SORTS, sort, desc, offset, csv_out, "group_id")
    for x in found:
        x["first_seen"], x["last_lost"] = str(x["first_seen"] or ""), str(x["last_lost"] or "")
        x["not_current_share"] = None if x["not_current_share"] is None else round(float(x["not_current_share"]), 3)
    return {"edition": "full", "as_of": str(latest_snapshot(c)[0]), "total": total, "offset": int(offset or 0), "page": LIST_PAGE,
            "rows": found, "facets": {"current": ["yes", "no"], "named_only": ["yes", "no"]}}


REMOVED_SORTS = {"removed_by": "removed_by", "lifeboat_release_on": "lifeboat_release_on", "title": "lower(COALESCE(title, id))",
                 "owner": "lower(owner)", "kind": "kind", "item_type": "item_type", "reason_code": "reason_code",
                 "feature_gb": "feature_gb", "file_gb": "file_gb", "last_seen": "last_seen", "lifeboat_state": "lifeboat_state"}


def removed_list(c, named, q="", kind="", reason="", release="", held="", sort="removed_by", desc=True, offset=0, csv_out=False):
    """As the DuckDB queries.removed_list."""
    if not named or not has(c, "REMOVED_Record"):
        return None
    where, params = ["TRUE"], []
    if q:
        where.append("(lower(COALESCE(title, '')) LIKE %s OR lower(owner) LIKE %s OR id = %s)")
        params += [f"%{q.lower()}%", f"%{q.lower()}%", q.strip().lower()]
    for col, v in (("kind", kind), ("reason_code", reason)):
        if v:
            where.append(f"{col} = %s")
            params.append(v)
    if release in ("reached", "not yet"):
        where.append("lifeboat_release_on <= current_date" if release == "reached" else "lifeboat_release_on > current_date")
    if held == "substituted":
        where.append("owner_substituted")
    base_ = f"SELECT * FROM removed_record WHERE {' AND '.join(where)}"
    total, found = _listing(c, base_, params, REMOVED_SORTS, sort, desc, offset, csv_out, "kind, id")
    for x in found:
        x["feature_gb"], x["file_gb"] = r(x["feature_gb"] or 0), r(x["file_gb"] or 0)
        for k in ("last_seen", "removed_by", "lifeboat_release_on"):
            x[k] = "" if x[k] is None else str(x[k])[:10]
    out = {"edition": "full", "as_of": str(latest_snapshot(c)[0]), "total": total, "offset": int(offset or 0), "page": LIST_PAGE,
           "rows": found, "facets": {"type": ["item", "account"], "reason": _facet(c, "REMOVED_Record", "reason_code"),
                                     "release": ["reached", "not yet"], "held": ["substituted"]}}
    if not csv_out:
        out.update(lookups(c, [x["owner"] for x in found] + [x["id"] for x in found]))
    return out


def removals_done(c, named):
    """As the DuckDB queries.removals_done."""
    if not named:
        return None
    if not has(c, "DELETE_Set"):
        return {"edition": "full", "sets": [], "actions": {}}
    sets = rows(c, """SELECT s.*, (SELECT MAX(acted_at) FROM delete_action a WHERE a.set_id = s.set_id AND a.phase = 'live') AS live_at
                      FROM delete_set s ORDER BY created_at DESC""")
    acts = rows(c, 'SELECT *, acted_at AS "at" FROM delete_action ORDER BY acted_at DESC, target_id') if has(c, "DELETE_Action") else []
    by_set = {}
    for a in acts:
        a.pop("acted_at", None); a["feature_gb"], a["file_gb"], a["at"] = r(a["feature_gb"]), r(a["file_gb"]), str(a["at"])[:16]
        by_set.setdefault(a["set_id"], []).append(a)
    for s_ in sets:
        s_["created_at"], s_["live_at"] = str(s_["created_at"])[:16], str(s_["live_at"] or "")[:16]
        runs_ = {}
        for a in by_set.get(s_["set_id"], []):
            v = runs_.setdefault(a["run_id"], {"run_id": a["run_id"], "phase": a["phase"], "at": a["at"], "delete": 0, "skip": 0, "feature_gb": 0.0})
            if a["result"] in ("deleted", "done", "made private", "disabled", "shared again", "enabled") \
                    or (a["action"] or "").startswith("would ") and a["action"] != "would skip":
                v["delete"] += 1; v["feature_gb"] = r(v["feature_gb"] + a["feature_gb"])
            else:
                v["skip"] += 1
        s_["runs"] = sorted(runs_.values(), key=lambda v: v["at"], reverse=True)
    restores = {}
    if has(c, "DELETE_Restore"):
        for x in rows(c, """SELECT set_id, item_id, restored_id, restored_url, owner, restored_at, passed, failed_tests
                            FROM delete_restore ORDER BY restored_at"""):
            x["restored_at"] = str(x["restored_at"] or "")[:16]
            restores.setdefault(x["set_id"], {}).setdefault(x["item_id"], []).append(x)
    return {"edition": "full", "sets": sets, "actions": by_set, "restores": restores,
            **lookups(c, [a["owner"] for a in acts] + [a["target_id"] for a in acts])}


def evidence(c, named, kind, key):
    """As the DuckDB queries.evidence."""
    if not named:
        return None
    key = (key or "").strip()
    first = lambda sql, p: (lambda r_: r_[0] if r_ else None)(rows(c, sql, p))
    if kind == "item" and has(c, "LIFEBOAT_Evidence"):
        found = first("SELECT * FROM lifeboat_evidence WHERE item_id = %s", [key])
    elif kind == "account" and has(c, "LIFEBOAT_AccountCheck"):
        found = first("SELECT * FROM lifeboat_accountcheck WHERE lower(account) = %s ORDER BY verified_at DESC LIMIT 1", [key.lower()])
    elif kind == "group" and has(c, "LIFEBOAT_GroupCheck"):
        found = first("SELECT * FROM lifeboat_groupcheck WHERE group_id = %s ORDER BY verified_at DESC LIMIT 1", [key.lower()])
    elif kind == "set" and has(c, "DELETE_Evidence"):
        found = rows(c, "SELECT * FROM delete_evidence WHERE set_id = %s ORDER BY run_id, target_kind, target_id", [key]) or None
        return None if found is None else {"edition": "full", "set_id": key, "rows": [{k: (str(v) if v is not None and k in ("frozen_at", "checked_at") else v)
                                                                                        for k, v in x.items()} for x in found]}
    else:
        return None
    if not found:
        return None
    out = {k: (str(v) if isinstance(v, (datetime.date, datetime.datetime)) else v) for k, v in found.items() if k != "evidence"}
    out["evidence"] = json.loads(found["evidence"]) if found.get("evidence") else None
    return {"edition": "full", "kind": kind, **out}


def sweep(c, named):
    """As the DuckDB queries.sweep."""
    if not named:
        return None
    if not has(c, "LIFEBOAT_Check"):
        return {"edition": "full", "years": [], "months": [], "failures": [], "runs": [], "queue": None, "accounts": None}
    L = latest_check(c, ["backup_year", "passed", "found", "item_owner", "created", "failed_tests"]) + " l"
    restored = {y for (y,) in fetch(c, "SELECT DISTINCT year FROM lifeboat_restoredyears")} if has(c, "LIFEBOAT_RestoredYears") else set()
    years = rows(c, f"""SELECT backup_year AS year, COUNT(*) AS checked, COUNT(*) FILTER (WHERE passed) AS passed,
        COUNT(*) FILTER (WHERE found = false) AS missing, COUNT(*) FILTER (WHERE found AND NOT passed) AS failed,
        COUNT(DISTINCT lower(item_owner)) AS owners FROM {L} WHERE backup_year IS NOT NULL GROUP BY 1 ORDER BY 1""")
    for y in years:
        y["restored"] = y["year"] in restored
    months = rows(c, f"""SELECT backup_year AS year, CAST(extract(month FROM created) AS integer) AS month, COUNT(*) AS checked,
        COUNT(*) FILTER (WHERE found = false) AS missing FROM {L}
        WHERE backup_year IN (SELECT backup_year FROM {L} GROUP BY 1 HAVING COUNT(*) FILTER (WHERE found = false) > 0)
        GROUP BY 1, 2 ORDER BY 1, 2""")
    failures = rows(c, f"""SELECT trim(t) AS test, COUNT(*) AS items FROM (SELECT unnest(string_to_array(failed_tests, ',')) AS t FROM {L}
        WHERE found AND NOT passed AND COALESCE(failed_tests, '') <> '') x GROUP BY 1 ORDER BY 2 DESC""")
    run_cols = columns_of(c, "LIFEBOAT_Runs") if has(c, "LIFEBOAT_Runs") else set()
    runs_, queue = [], None
    if run_cols:
        b = "batch" if "batch" in run_cols else "NULL::text AS batch"
        qs = "queue_size" if "queue_size" in run_cols else "NULL::integer AS queue_size"
        ck = "checked" if "checked" in run_cols else "NULL AS checked"
        cf = "carried_forward" if "carried_forward" in run_cols else "NULL AS carried_forward"
        runs_ = rows(c, f'SELECT run_id, "at", {b}, {qs}, items, passed, {ck}, {cf}, seconds FROM {all_runs(c)} r ORDER BY "at" DESC LIMIT 60')
        for r_ in runs_:
            r_["at"] = str(r_["at"])[:16]
        last = next((r_ for r_ in runs_ if (r_["batch"] or "").startswith("owners-") and r_["queue_size"]), None)
        if last:
            done = int(last["batch"].split("-")[2])
            queue = {"done": done, "size": last["queue_size"], "batch": last["batch"], "at": last["at"]}
            # the passes through the owner order (Dan, 9 December 2026: "a section that describes the user sweeps so I
            # can know where we are at"): each start is a batch owners-1-..., each finish a batch reaching the end
            p = rows(c, f"""SELECT COUNT(*) FILTER (WHERE batch LIKE 'owners-1-%%') AS starts,
                    MAX("at") FILTER (WHERE batch LIKE 'owners-1-%%') AS started,
                    COUNT(*) FILTER (WHERE queue_size > 0 AND CAST(split_part(batch, '-', 3) AS integer) >= queue_size) AS finished,
                    MAX("at") FILTER (WHERE queue_size > 0 AND CAST(split_part(batch, '-', 3) AS integer) >= queue_size) AS last_finished,
                    COUNT(*) FILTER (WHERE "at" >= (SELECT MAX("at") FROM {all_runs(c)} s WHERE s.batch LIKE 'owners-1-%%')) AS batches
                FROM {all_runs(c)} r WHERE batch ~ '^owners-[0-9]+-[0-9]+$'""")[0]
            queue.update({k: (str(v)[:16] if k in ("started", "last_finished") and v else v) for k, v in p.items()})
    accounts = None
    if has(c, "LIFEBOAT_AccountCheck"):
        accounts = rows(c, f"""SELECT COUNT(*) AS checked, COUNT(*) FILTER (WHERE complete) AS complete,
                COUNT(*) FILTER (WHERE NOT complete AND lifeboat_account_exists) AS incomplete,
                COUNT(*) FILTER (WHERE NOT lifeboat_account_exists) AS no_account,
                COALESCE(SUM(items), 0) AS items, COALESCE(SUM(items_confirmed), 0) AS items_confirmed,
                COALESCE(SUM(groups_owned), 0) AS groups, COALESCE(SUM(groups_in_lifeboat), 0) AS groups_in_lifeboat,
                MAX(verified_at) AS newest
            FROM {both(c, "lifeboat_accountcheck", "account", "verified_at", ["complete", "lifeboat_account_exists", "items",
                                                                              "items_confirmed", "groups_owned", "groups_in_lifeboat"])} a""")[0]
        accounts["newest"] = str(accounts["newest"] or "")[:16]
    totals = rows(c, f"""SELECT COUNT(*) AS checked, COUNT(*) FILTER (WHERE passed) AS passed, COUNT(*) FILTER (WHERE found = false) AS missing,
        COUNT(*) FILTER (WHERE found AND NOT passed) AS failed, COUNT(DISTINCT lower(item_owner)) AS owners, MAX(checked_at) AS newest FROM {L}""")[0]
    totals["newest"] = str(totals["newest"] or "")[:16]
    since = one(c, f"SELECT COUNT(*) FROM {L} WHERE checked_at >= (SELECT MAX(checked_at) FROM {L}) - INTERVAL '24 hours'")[0]
    return {"edition": "full", "totals": totals, "last_24h": since, "queue": queue, "accounts": accounts, "years": years, "months": months,
            "failures": failures, "runs": runs_}


def dependencies(c, named):
    """As the DuckDB queries.dependencies."""
    if not named:
        return None
    import os as _o
    import sys as _s
    _s.path.insert(0, _o.path.join(_o.path.dirname(_o.path.dirname(_o.path.abspath(__file__))), "tools"))
    from dependency_types import DEFINITION_TYPES, RELATED_TYPES
    types = sorted(DEFINITION_TYPES | RELATED_TYPES)
    have_item = has(c, "DASH_Item")
    kind_of = lambda t: "map or app (definition read)" if t in DEFINITION_TYPES else "service (registered links)"
    if not has(c, "AGOL_ItemDepsRead"):
        totals = rows(c, "SELECT item_type, COUNT(*) AS items FROM dash_item WHERE item_type = ANY(%s) GROUP BY 1", [types]) if have_item else []
        return {"edition": "full", "by_type": [{**t, "mapped": 0, "errors": 0, "links": 0, "skipped": 0, "kind": kind_of(t["item_type"])}
                                               for t in totals], "via": [], "runs": [], "errors": [], "started": False}
    by_type = rows(c, """WITH e AS (SELECT item_type, COUNT(*) AS items FROM dash_item WHERE item_type = ANY(%s) GROUP BY 1),
        r AS (SELECT item_type, COUNT(*) FILTER (WHERE status NOT LIKE 'error%%') AS mapped, COUNT(*) FILTER (WHERE status LIKE 'error%%') AS errors,
                     SUM(links) AS links, COUNT(*) FILTER (WHERE status LIKE 'skipped%%') AS skipped FROM agol_itemdepsread GROUP BY 1)
        SELECT e.item_type, e.items, COALESCE(r.mapped, 0) AS mapped, COALESCE(r.errors, 0) AS errors, COALESCE(r.skipped, 0) AS skipped,
               COALESCE(r.links, 0) AS links FROM e LEFT JOIN r USING (item_type) ORDER BY e.items DESC""", [types]) if have_item else []
    for t in by_type:
        t["kind"] = kind_of(t["item_type"])
    via = rows(c, "SELECT via, COUNT(*) AS links, COUNT(DISTINCT item_id) AS items FROM agol_itemdeps GROUP BY 1 ORDER BY 2 DESC") \
        if has(c, "AGOL_ItemDeps") else []
    runs_ = rows(c, "SELECT * FROM agol_itemdepsruns ORDER BY started DESC LIMIT 30") if has(c, "AGOL_ItemDepsRuns") else []
    for r_ in runs_:
        end = r_.get("finished") or r_.get("last_word")
        mins = (end - r_["started"]).total_seconds() / 60 if end and r_.get("started") else None
        r_["minutes"] = round(mins, 1) if mins is not None else None
        r_["per_minute"] = round(r_["read"] / mins) if mins and r_.get("read") else None
        r_["status"] = r_.get("status") or ("finished" if r_.get("finished") else "")
        r_["started"], r_["finished"] = str(r_["started"])[:16], str(r_["finished"] or "")[:16]
        for k in ("last_word",):
            r_[k] = str(r_.get(k) or "")[:16]
    errors = rows(c, """SELECT r.item_id, r.item_type, r.status, CAST(r.read_at AS text) AS read_at, i.title, i.owner
        FROM agol_itemdepsread r LEFT JOIN dash_item i USING (item_id) WHERE r.status LIKE 'error%%' ORDER BY r.read_at DESC LIMIT 200""") \
        if have_item else []
    return {"edition": "full", "by_type": by_type, "via": via, "runs": runs_, "errors": errors, "started": True}


def sweep_items(c, named, key):
    """As the DuckDB queries.sweep_items."""
    if not named or not has(c, "LIFEBOAT_Check"):
        return None
    what, _, state = (key or "").partition(":")
    cond = {"missing": "found = false", "failed": "found AND NOT passed", "problems": "NOT passed", "passed": "passed"}.get(state)
    if cond is None:
        return None
    params = []
    if what.startswith("test-"):
        cond += " AND %s = ANY(SELECT trim(x) FROM unnest(string_to_array(COALESCE(failed_tests, ''), ',')) AS x)"
        params.append(what[5:])
    elif len(what) == 7 and what[4] == "-" and what[:4].isdigit() and what[5:].isdigit():
        cond += " AND backup_year = %s AND extract(month FROM created) = %s"
        params += [int(what[:4]), int(what[5:])]
    elif what.isdigit():
        cond += " AND backup_year = %s"
        params.append(int(what))
    elif what != "all":
        return None
    items = rows(c, f"""SELECT item_id, title, item_type, item_owner AS owner, CAST(created AS date) AS created, backup_year,
        CASE WHEN passed THEN 'passed' WHEN found = false THEN 'missing' ELSE 'failed' END AS state, failed_tests,
        CAST(checked_at AS text) AS checked_at, run_id, agol_url, lifeboat_url FROM {latest_check(c, SWEEP_ITEM_COLS)} l WHERE {cond}
        ORDER BY lower(item_owner), created, item_id""", params)
    login = {}
    if has(c, "DASH_Account"):
        names = sorted({(x["owner"] or "").lower() for x in items})
        if names:
            login = {u: str(l_ or "")[:10] for u, l_ in fetch(c, 'SELECT lower("user"), last_login FROM dash_account WHERE lower("user") = ANY(%s)', [names])}
    for x in items:
        x["created"], x["checked_at"] = str(x["created"] or ""), (x["checked_at"] or "")[:16]
        x["owner_last_login"] = login.get((x["owner"] or "").lower(), "")
    size = {}
    if has(c, "DASH_Item") and items:
        size = {i: (f or 0.0, g or 0.0) for i, f, g in fetch(
            c, "SELECT item_id, feature_gb, file_gb FROM dash_item WHERE item_id = ANY(%s)", [[x["item_id"] for x in items]])}
    for x in items:
        x["feature_gb"], x["file_gb"] = (r(v) for v in size.get(x["item_id"], (None, None))) if x["item_id"] in size else (None, None)
    owners = {}
    for x in items:
        o = owners.setdefault((x["owner"] or "").lower(), {"owner": x["owner"], "last_login": x["owner_last_login"], "items": 0, "items_gb": 0.0,
                                                          "missing": 0, "missing_gb": 0.0, "failed": 0, "failed_gb": 0.0, "passed": 0, "passed_gb": 0.0})
        gb_ = (x["feature_gb"] or 0) + (x["file_gb"] or 0)
        o["items"] += 1
        o["items_gb"] = r(o["items_gb"] + gb_)
        o[x["state"]] += 1
        o[x["state"] + "_gb"] = r(o[x["state"] + "_gb"] + gb_)
    return {"edition": "full", "key": key, "items": items, "owners": sorted(owners.values(), key=lambda o: -o["items"]),
            **lookups(c, [x["owner"] for x in items])}


# Credits (kubernetes-config#312; Dan, 9 December 2026: "track the credit usage and remaining balance over time"). Feature
# storage is charged at 2.4 credits per 10 MB a month; a month here is 365/12 days.
FEATURE_CREDITS_PER_MB_MONTH = 0.24


def credits(c, named):
    """The balance over time, the use per day (storage and transactions), per month and service, the accounts using the
    most transaction credits, each account's feature storage now as credits a month (the item history, scaled to what
    was billed), the storage that went, by month and account, and the credit reports against the daily use."""
    if not named:
        return None
    out = {"edition": "full", "balance": [], "daily": [], "monthly": [], "accounts": [], "storage": [], "gone": [],
           "gone_owners": [], "reports": [], "rate": None}
    if has(c, "CREDITS_Balance"):
        out["balance"] = rows(c, """SELECT CAST(taken_at AS text) AS at, available_credits AS credits, license_type,
            CAST(license_expires AS date) AS expires FROM credits_balance ORDER BY taken_at""")
    if has(c, "CREDITS_UsageKind"):
        out["daily"] = rows(c, """SELECT CAST(day AS text) AS day,
                COALESCE(SUM(credits) FILTER (WHERE etype = 'stg'), 0) AS storage,
                COALESCE(SUM(credits) FILTER (WHERE etype <> 'stg'), 0) AS transactions
            FROM credits_usagekind GROUP BY day ORDER BY day""")
        last = one(c, "SELECT MAX(day) FROM credits_usagekind")[0]
        if last:
            r = one(c, """SELECT COALESCE(SUM(credits), 0), COUNT(DISTINCT day) FROM credits_usagekind
                WHERE day > CAST(%s AS date) - 30""", [last])
            out["rate"] = {"last_day": str(last), "days": r[1], "per_day": float(r[0]) / r[1] if r[1] else None}
        out["accounts"] = rows(c, """WITH m AS (SELECT MAX(day) AS last FROM credits_usagekind)
            SELECT u.username,
                   SUM(u.credits) FILTER (WHERE u.day > m.last - 30) AS d30,
                   SUM(u.credits) FILTER (WHERE u.day > m.last - 365) AS d365,
                   SUM(u.credits) AS total, MIN(u.day) AS first_day, MAX(u.day) AS last_day
            FROM credits_usagekind u CROSS JOIN m
            WHERE u.etype <> 'stg' AND u.username <> ''
            GROUP BY u.username ORDER BY total DESC, u.username LIMIT 300""")
        for a in out["accounts"]:
            a["first_day"], a["last_day"] = str(a["first_day"]), str(a["last_day"])
    if has(c, "CREDITS_Usage"):
        out["monthly"] = rows(c, """SELECT to_char(day, 'YYYY-MM') AS month, stype, SUM(credits) AS credits, COUNT(DISTINCT day) AS days
            FROM credits_usage GROUP BY 1, 2 ORDER BY 1, 2""")
    if has(c, "HIST_OrganizationItems"):
        # each item's newest row; the items in the newest snapshot are here now, the rest went on their last day seen
        last_rows = """(SELECT DISTINCT ON ("item id") "item id" AS item_id, owner, "feature storage size" AS fs_mb,
                        "file storage size" AS file_mb, last_seen FROM hist_organizationitems ORDER BY "item id", last_seen DESC)"""
        newest = one(c, "SELECT MAX(last_seen) FROM hist_organizationitems")[0]
        total_mb = one(c, f"SELECT COALESCE(SUM(fs_mb), 0) FROM {last_rows} l WHERE last_seen = %s", [newest])[0] if newest else 0
        scale = None
        if has(c, "CREDITS_Usage") and total_mb:
            billed = one(c, """SELECT SUM(credits) / COUNT(DISTINCT day) FROM credits_usage
                WHERE stype = 'features' AND username = '' AND day > (SELECT MAX(day) FROM credits_usage) - 7""")[0]
            if billed:
                scale = float(billed) * 365 / 12 / (float(total_mb) * FEATURE_CREDITS_PER_MB_MONTH)
        out["storage_scale"] = scale
        out["storage_total_mb"] = float(total_mb or 0)
        out["storage_as_of"] = str(newest or "")
        out["storage"] = rows(c, f"""SELECT owner, COUNT(*) AS items, SUM(fs_mb) AS feature_mb, SUM(file_mb) AS file_mb
            FROM {last_rows} l WHERE last_seen = %s GROUP BY owner HAVING SUM(fs_mb) > 0
            ORDER BY feature_mb DESC, owner LIMIT 300""", [newest]) if newest else []
        out["gone"] = rows(c, f"""SELECT to_char(last_seen, 'YYYY-MM') AS month, COUNT(*) AS items, COUNT(DISTINCT owner) AS owners,
                COALESCE(SUM(fs_mb), 0) AS feature_mb, COALESCE(SUM(file_mb), 0) AS file_mb
            FROM {last_rows} l WHERE last_seen < %s GROUP BY 1 ORDER BY 1""", [newest]) if newest else []
        out["gone_owners"] = rows(c, f"""SELECT owner, to_char(last_seen, 'YYYY-MM') AS month, COUNT(*) AS items,
                COALESCE(SUM(fs_mb), 0) AS feature_mb, COALESCE(SUM(file_mb), 0) AS file_mb,
                CAST(MIN(last_seen) AS text) AS first_gone, CAST(MAX(last_seen) AS text) AS last_gone
            FROM {last_rows} l WHERE last_seen < %s GROUP BY 1, 2 HAVING COALESCE(SUM(fs_mb), 0) + COALESCE(SUM(file_mb), 0) > 0
            ORDER BY feature_mb DESC, owner, month LIMIT 300""", [newest]) if newest else []
    if has(c, "CREDITS_Report"):
        usage = "credits_usagekind" if has(c, "CREDITS_UsageKind") else None
        out["reports"] = rows(c, f"""WITH t AS (SELECT item_id, SUM(credits) AS total,
                    SUM(credits) FILTER (WHERE service LIKE '%%Storage%%') AS storage FROM credits_reportusage GROUP BY 1)
                {", u AS (SELECT day, SUM(credits) AS c, COUNT(*) AS n FROM credits_usagekind GROUP BY 1), d AS (SELECT day FROM credits_usagedays)" if usage else ""}
            SELECT r.item_id, r.title, r.kind, CAST(r.period_start AS date) AS period_start, CAST(r.period_end AS date) AS period_end,
                   r.generated, t.total, t.storage
                   {", SUM(u.c) AS usage_total, COUNT(d.day) AS usage_days" if usage else ", NULL AS usage_total, 0 AS usage_days"}
            FROM credits_report r JOIN t USING (item_id)
            {"LEFT JOIN d ON d.day BETWEEN CAST(r.period_start AS date) AND CAST(r.period_end AS date) LEFT JOIN u ON u.day = d.day" if usage else ""}
            GROUP BY r.item_id, r.title, r.kind, r.period_start, r.period_end, r.generated, t.total, t.storage
            ORDER BY r.period_start, r.kind, r.item_id""")
        for r_ in out["reports"]:
            r_["period_start"], r_["period_end"] = str(r_["period_start"]), str(r_["period_end"])
    if has(c, "CREDITS_UsageKind") and has(c, "CREDITS_Usage"):
        out["nonstorage"] = nonstorage(c)
    return out


# Use other than storage, by year (kubernetes-config#341; Dan, 15 December 2026: report "how many credits for non-storage
# uses TAMU consumes in a normal year", by calendar and fiscal year, D-0202; and "I need to be able to see which users
# were charging what kinds of credits so that we can make a decision about credit usage going forward").
# A service type (stype) of the usage API mixes storage and use for these: checked against the storage/use split
# (etype 'stg') on 15 December 2026, every other stype is use only, and tile generation is the one use inside them,
# taken from the kinds (etype 'tilegencnt'). A month's total is always the kinds' non-storage total; a service the
# split misses shows as "Other".
CREDIT_STORAGE_STYPES = ("features", "portal", "imagery", "scene", "tiles", "vectortiles", "notebooks")
# the usage API's service types, named as the credit reports name them, so a year of both reads as one list
CREDIT_SERVICE_NAMES = {"geoenrich": "GeoEnrichment", "geocode": "Geocoding", "naservicearea": "Service Areas",
                        "naodresult": "Origin Destination Cost Matrix", "nacfroute": "Closest Facility Routes",
                        "natsproute": "Optimized Routes", "nasimpleroute": "Simple Routes",
                        "nalademandpoint": "Location-Allocation", "spanalysis": "Spatial Analysis",
                        "intanalysismodel": "ModelBuilder - Interactive", "imganalysis": "Imagery Analysis",
                        "demogmaps": "Demographic Maps", "intdatapipelines": "Data Pipelines - Interactive",
                        "tilegen": "Tile Generation"}
TILE_GENERATION = "Tile Generation"
ONE_OFF_FACTOR = 5          # a month more than this many times the median month is a one-off


def _month_days(month):
    y, m = int(month[:4]), int(month[5:7])
    return ((datetime.date(y + (m == 12), m % 12 + 1, 1)) - datetime.date(y, m, 1)).days


def _year_keys(month):
    """A month's calendar year ("2025") and fiscal year ("FY2026": September 2025 to August 2026)."""
    y, m = int(month[:4]), int(month[5:7])
    return [("calendar", str(y)), ("fiscal", f"FY{y + 1 if m >= 9 else y}")]


def _year_days(kind, label):
    y = int(label[-4:])
    start = datetime.date(y, 1, 1) if kind == "calendar" else datetime.date(y - 1, 9, 1)
    end = datetime.date(y + 1, 1, 1) if kind == "calendar" else datetime.date(y, 9, 1)
    return (end - start).days


def credit_service(stype):
    return CREDIT_SERVICE_NAMES.get(stype, stype)


def nonstorage_years(taken, daily_total, daily_svc, report_svc, account_rows=(), classes=None):
    """Pure: the years of use other than storage, and each account's use in each.

    taken        {month "YYYY-MM": days of daily use taken}
    daily_total  {month: non-storage credits that month, from the kinds}
    daily_svc    {month: {service name: credits}}, from the services (and tile generation)
    report_svc   {month: {service name: credits}}, from the monthly credit reports, storage left out
    account_rows [(month, username, service name, credits, first day, last day)], daily use only
    classes      {norm(username): classification}

    A month whose every day is taken comes from the daily use; else from its monthly report if there is one; else from
    the days taken (partial). One-off months: more than ONE_OFF_FACTOR times the median of the complete months."""
    months = {}
    for m in sorted(set(taken) | set(report_svc)):
        full = _month_days(m)
        if taken.get(m, 0) >= full:
            svc = dict(daily_svc.get(m, {}))
            total = float(daily_total.get(m, 0) or 0)
            src, days = "daily", full
        elif m in report_svc:
            svc = dict(report_svc[m])
            total = float(sum(report_svc[m].values()))
            src, days = "report", full
        else:
            svc = dict(daily_svc.get(m, {}))
            total = float(daily_total.get(m, 0) or 0)
            src, days = "partial", taken.get(m, 0)
        other = total - sum(svc.values())
        if abs(other) >= 0.5:
            svc["Other"] = other
        months[m] = {"month": m, "total": total, "days": days, "source": src, "services": svc}
    complete = sorted(x["total"] for x in months.values() if x["source"] != "partial")
    median = (complete[len(complete) // 2] if len(complete) % 2 else (complete[len(complete) // 2 - 1] + complete[len(complete) // 2]) / 2) if complete else None
    for x in months.values():
        x["one_off"] = bool(median and x["source"] != "partial" and x["total"] > ONE_OFF_FACTOR * median)
    years = {}
    for m, x in months.items():
        for kind, label in _year_keys(m):
            y = years.setdefault((kind, label), {"kind": kind, "year": label, "total": 0.0, "days": 0, "year_days": _year_days(kind, label),
                                                 "one_off": [], "one_off_total": 0.0, "services": {}, "months": []})
            y["total"] += x["total"]
            y["days"] += x["days"]
            y["months"].append({"month": m, "total": round(x["total"], 2), "source": x["source"], "days": x["days"], "one_off": x["one_off"]})
            if x["one_off"]:
                y["one_off"].append(m)
                y["one_off_total"] += x["total"]
            for k, v in x["services"].items():
                y["services"][k] = y["services"].get(k, 0.0) + v
    out = []
    for y in years.values():
        y["complete"] = y["days"] >= y["year_days"]
        y["without_one_off"] = round(y["total"] - y["one_off_total"], 2)
        y["total"], y["one_off_total"] = round(y["total"], 2), round(y["one_off_total"], 2)
        y["services"] = [{"service": k, "credits": round(v, 2)} for k, v in sorted(y["services"].items(), key=lambda kv: -kv[1]) if round(v, 2)]
        y["sources"] = {s_: sum(1 for x in y["months"] if x["source"] == s_) for s_ in ("daily", "report", "partial")}
        out.append(y)
    out.sort(key=lambda y: (y["kind"], y["year"]))
    # each account's use in each year: daily use only (the credit reports name no accounts here)
    classes = classes or {}
    acc = {}
    for m, user, service, credits_, first, last in account_rows:
        if not user or not credits_:
            continue
        for kind, label in _year_keys(m):
            a = acc.setdefault((kind, label, user), {"kind": kind, "year": label, "username": user, "total": 0.0, "services": {},
                                                    "first_day": str(first), "last_day": str(last)})
            a["total"] += float(credits_)
            a["services"][service] = a["services"].get(service, 0.0) + float(credits_)
            a["first_day"], a["last_day"] = min(a["first_day"], str(first)), max(a["last_day"], str(last))
    accounts = []
    for a in acc.values():
        top = max(a["services"].items(), key=lambda kv: kv[1])
        a["largest"], a["largest_credits"] = top[0], round(top[1], 2)
        a["services"] = {k: round(v, 2) for k, v in sorted(a["services"].items(), key=lambda kv: -kv[1])}
        a["total"] = round(a["total"], 2)
        a["classification"] = classes.get(norm(a["username"]), "")
        accounts.append(a)
    accounts.sort(key=lambda a: (a["kind"], a["year"], -a["total"], a["username"]))
    return {"years": out, "accounts": accounts, "median_month": round(median, 2) if median is not None else None,
            "one_off_factor": ONE_OFF_FACTOR, "storage_stypes": list(CREDIT_STORAGE_STYPES)}


def nonstorage(c):
    """The years of use other than storage (nonstorage_years), from the job's credit tables."""
    storage = list(CREDIT_STORAGE_STYPES)
    taken = {m: n_ for m, n_ in fetch(c, "SELECT to_char(day, 'YYYY-MM'), COUNT(DISTINCT day) FROM credits_usagedays GROUP BY 1")} \
        if has(c, "CREDITS_UsageDays") else {}
    daily_total, daily_svc = {}, {}
    for m, nonstg, tilegen in fetch(c, """SELECT to_char(day, 'YYYY-MM'), COALESCE(SUM(credits) FILTER (WHERE etype <> 'stg'), 0),
            COALESCE(SUM(credits) FILTER (WHERE etype = 'tilegencnt'), 0) FROM credits_usagekind GROUP BY 1"""):
        daily_total[m] = float(nonstg)
        if tilegen:
            daily_svc.setdefault(m, {})[TILE_GENERATION] = float(tilegen)
    for m, stype, cr in fetch(c, """SELECT to_char(day, 'YYYY-MM'), stype, SUM(credits) FROM credits_usage
            WHERE NOT (stype = ANY(%s)) GROUP BY 1, 2""", [storage]):
        svc = daily_svc.setdefault(m, {})
        svc[credit_service(stype)] = svc.get(credit_service(stype), 0.0) + float(cr)
    report_svc = {}
    if has(c, "CREDITS_Report") and has(c, "CREDITS_ReportUsage"):
        # one report a month: the newest, if a month was reported twice
        for m, service, cr in fetch(c, """WITH r AS (SELECT DISTINCT ON (to_char(period_start, 'YYYY-MM')) item_id,
                    to_char(period_start, 'YYYY-MM') AS month FROM credits_report WHERE kind = 'monthly'
                    ORDER BY to_char(period_start, 'YYYY-MM'), generated DESC NULLS LAST, item_id)
                SELECT r.month, u.service, SUM(u.credits) FROM r JOIN credits_reportusage u USING (item_id)
                WHERE u.service NOT LIKE '%%Storage%%' GROUP BY 1, 2"""):
            if cr:
                report_svc.setdefault(m, {})[service] = float(cr)
    account_rows = fetch(c, """SELECT to_char(day, 'YYYY-MM'), username, stype, SUM(credits), MIN(day), MAX(day) FROM credits_usage
            WHERE username <> '' AND NOT (stype = ANY(%s)) GROUP BY 1, 2, 3
        UNION ALL
        SELECT to_char(day, 'YYYY-MM'), username, 'tilegen', SUM(credits), MIN(day), MAX(day) FROM credits_usagekind
            WHERE username <> '' AND etype = 'tilegencnt' GROUP BY 1, 2""", [storage])
    account_rows = [(m, u, credit_service(st), cr, f, l_) for m, u, st, cr, f, l_ in account_rows]
    classes = {norm(u): cls for u, cls in fetch(c, 'SELECT "user", classification FROM dash_account')} if has(c, "DASH_Account") else {}
    return nonstorage_years(taken, daily_total, daily_svc, report_svc, account_rows, classes)



# Plan a set (kubernetes-config#331; Dan, 14 December 2026: "a way to show the users who are proposed to be removed from
# this test as well as their number of items and the data volumes for each, with a way to select/configure who will be
# removed per test ... basically - what if tests", then "1a"). The page works out what-if sets from this, in the browser;
# the set it builds goes to the delete batch, and from there through the ledger, the dry run and the maintainer's go-ahead.
PLAN_LONG_GONE_YEARS = 3            # tools/delete_live.LONG_GONE_YEARS
PLAN_TAMU_DOMAINS = ("tamu.edu", "tamus.edu")
FEATURE_CREDITS_PER_MB_MONTH = 0.24   # 2.4 credits per 10 MB a month (tools/credits.py)
FILE_CREDITS_PER_GB_MONTH = 1.2       # file storage: 1.2 credits per GB a month


def _tamu(a):
    d = (a or "").strip().lower().rsplit("@", 1)[-1]
    return any(d == t or d.endswith("." + t) for t in PLAN_TAMU_DOMAINS)


def _plan_item_sql(c, where):
    """Each item of an account that is not current, with what decides whether it can go in a set: its backup, whether
    an item of a current owner uses it (the org-wide item dependencies), and the groups it is shared with."""
    return f"""
        WITH lb AS {latest_check(c, ["passed", "found", "group_ids"])},
        cur AS (SELECT key FROM dash_account WHERE classification = 'current'),
        used AS (SELECT DISTINCT d.depends_on AS item_id FROM agol_itemdeps d
                 JOIN dash_item u ON u.item_id = d.item_id JOIN cur ON cur.key = u.key)
        SELECT i.item_id, i.key, i.title, i.item_type, CAST(EXTRACT(YEAR FROM i.created) AS integer) AS year,
               CAST(i.created AS text) AS created, CAST(i.last_viewed AS text) AS last_viewed,
               COALESCE(i.feature_gb, 0) AS feature_gb, COALESCE(i.file_gb, 0) AS file_gb, i.share,
               CASE WHEN lb.item_id IS NULL THEN 'not checked' WHEN lb.passed THEN 'confirmed'
                    WHEN lb.found = false THEN 'missing' ELSE 'failed' END AS backup,
               used.item_id IS NOT NULL AS used_by_current, lb.group_ids
        FROM dash_item i JOIN dash_account a ON a.key = i.key
        LEFT JOIN lb ON lb.item_id = i.item_id
        LEFT JOIN used ON used.item_id = i.item_id
        WHERE a.classification <> 'current' AND {where}
        ORDER BY i.key, i.item_id"""


def _plan_current_groups(c):
    """The groups with at least one current member, from each group's newest read."""
    if not has(c, "AGOL_Group"):
        return set()
    cur = {(u or "").strip().lower() for (u,) in fetch(c, "SELECT \"user\" FROM dash_account WHERE classification = 'current'")}
    out = set()
    for gid, members in fetch(c, "SELECT DISTINCT ON (group_id) group_id, members FROM agol_group ORDER BY group_id, read_at DESC"):
        if any((m or "").strip().lower() in cur for m in (json.loads(members or "null") or [])):
            out.add(gid)
    return out


def _plan_reason(it, cur_groups):
    """Why an item cannot go in a set, or "" (the year is the page's choice)."""
    if it["backup"] != "confirmed":
        return "backup " + it["backup"]
    if it["used_by_current"]:
        return "used by a current owner's item"
    if any(g in cur_groups for g in (json.loads(it["group_ids"] or "null") or [])):
        return "shared with a group that has a current member"
    return ""


def plan(c, named):
    """Every account that is not current and owns content, with the tests of the unreachable-owner path
    (tools/delete_live.unreachable, as the site can see them) and its items summed by creation year and by whether they
    can go in a set. The page filters and sums these as the maintainer changes the settings."""
    if not named or not has(c, "DASH_Account") or not has(c, "DASH_Item"):
        return None
    today = datetime.date.today()
    try:
        floor = today.replace(year=today.year - PLAN_LONG_GONE_YEARS)
    except ValueError:
        floor = today.replace(year=today.year - PLAN_LONG_GONE_YEARS, day=28)
    supervised = set()
    if has(c, "HIST_Supervisors"):
        supervised = {(u or "").strip().lower() for (u,) in fetch(c, "SELECT DISTINCT useremail FROM hist_supervisors "
                                                                     "WHERE COALESCE(TRIM(manageremail), '') <> ''")}
    checks = {}
    if has(c, "LIFEBOAT_AccountCheck"):
        for a, ok, at in fetch(c, f"SELECT lower(account), complete, CAST(verified_at AS text) FROM "
                                  f"{both(c, 'lifeboat_accountcheck', 'lower(account)', 'verified_at', ['complete'])} x"):
            checks[a] = (ok, at)
    from entra_hold import held_accounts   # one rule, the same SQL on DuckDB and Postgres
    held = held_accounts(c)
    cur_groups = _plan_current_groups(c)
    owners = {}
    for a in rows(c, """SELECT key, "user", email, classification, status, supervisor, protected, role, last_login, joined,
                               items, feature_gb, file_gb FROM dash_account
                        WHERE classification <> 'current' AND COALESCE(items, 0) > 0 ORDER BY key"""):
        k = (a["key"] or "").strip().lower()
        addrs = sorted({norm(x) for x in (a["email"], a["user"]) if x and "@" in x})   # an SSO login keeps its _suffix, which norm() takes off
        last = (a["last_login"] or "")[:10] or None
        since = last or (a["joined"] or "")[:10] or None
        ok_, at = checks.get(k, checks.get((a["user"] or "").lower(), (None, None)))
        tests = {
            "not_in_entra": a["classification"] == "not in Entra",
            "no_supervisor": not (a["supervisor"] or "").strip() and not any(x in supervised for x in addrs),
            "tamu_only": bool(addrs) and all(_tamu(x) for x in addrs),
            "gone_3y": bool(since) and since <= floor.isoformat(),
        }   # the Lifeboat is per item (D-0196): an item whose copy is not confirmed is left out, with "backup ..." as its reason
        owners[k] = {"key": a["key"], "user": a["user"], "classification": a["classification"], "status": a["status"] or "",
                     "role": a["role"] or "", "protected": a["protected"] or "", "held": held.get(k, ""),
                     "last_login": last or "", "joined": (a["joined"] or "")[:10], "account_checked": at or "",
                     "tests": tests, "buckets": {}}
    for it in rows(c, _plan_item_sql(c, "COALESCE(a.items, 0) > 0")):
        o = owners.get((it["key"] or "").strip().lower())
        if not o:
            continue
        why = _plan_reason(it, cur_groups)
        shared = 1 if it["share"] in ("org", "public") else 0
        b = o["buckets"].setdefault((it["year"] or 0, why, shared), [0, 0.0, 0.0])
        b[0] += 1
        b[1] += float(it["feature_gb"] or 0)
        b[2] += float(it["file_gb"] or 0)
    out_owners = []
    for o in owners.values():
        o["buckets"] = [[y, why, sh, nn, round(f, 4), round(fi, 4)] for (y, why, sh), (nn, f, fi) in sorted(o["buckets"].items())]
        out_owners.append(o)
    years = {}
    if has(c, "LIFEBOAT_RestoredYears"):
        years = {int(y): w for y, w in fetch(c, "SELECT year, said_by FROM lifeboat_restoredyears "
                                                "WHERE exported_at = (SELECT MAX(exported_at) FROM lifeboat_restoredyears)")}
    monthly = None
    if has(c, "CREDITS_UsageKind"):
        monthly = (one(c, "SELECT SUM(credits) FROM credits_usagekind WHERE day > (SELECT MAX(day) FROM credits_usagekind) - 30") or [None])[0]
    lookup = (one(c, "SELECT MAX(value) FROM _meta WHERE key LIKE 'entra_ingested:%%'") or [None])[0] if has(c, "_meta") else None
    return {"edition": "full", "owners": out_owners, "restored_years": {str(k): v for k, v in sorted(years.items())},
            "rates": {"feature_per_mb_month": FEATURE_CREDITS_PER_MB_MONTH, "file_per_gb_month": FILE_CREDITS_PER_GB_MONTH},
            "monthly_credits": float(monthly) if monthly is not None else None, "long_gone_before": floor.isoformat(),
            "entra_lookup": lookup}


def plan_items(c, named, key):
    """One owner's items as the planner sees them: each with why it cannot go in a set, or "" if it can."""
    if not named or not has(c, "DASH_Item"):
        return None
    cur_groups = _plan_current_groups(c)
    out = []
    for it in rows(c, _plan_item_sql(c, "lower(i.key) = %s"), [str(key).strip().lower()]):
        out.append({k: it[k] for k in ("item_id", "title", "item_type", "year", "created", "last_viewed", "feature_gb",
                                       "file_gb", "share", "backup")} | {"why": _plan_reason(it, cur_groups)})
    return {"edition": "full", "key": key, "items": out}


# ---------------------------------------------------------------------------------------------------------------------
# The 30-day notice (D-0210, D-0211, 21 December 2026). Dan: "I need a way that I can export a list of all of the
# students who graduated last week + their supervisors - where they used to be in the student group and now are not -
# so I can import them into our CRM so I can send them a message that they have 30 days to handle their data before it
# is deleted." The site's Notices page and tools/notice.py (the workstation) both use what is here, so the list, the
# file and the batch id are the same wherever they are made.
#
# Who is due (D-0210): an account that, in the Entra membership history (site.entra_membership), left a student group
# ("Affiliation - student" or "Affiliation - student:enrolled:*"; not student:notenrolled) on or after the newest
# lookup's day less NOTICE_WINDOW_DAYS, and is no longer in it; that now holds an "Affiliation - affiliate:alumni@..." or
# "Affiliation - affiliate:formerstudent@..." group; that holds no current group now (entra_group.current_group, or any
# student:enrolled:*); that owns at least one item or group; that is not protected; and that is in no earlier batch.
#
# One row per recipient (2A): the student, and their supervisor when one is on record (the most recent non-empty one
# in HIST_Supervisors; CLAUDE.md "Supervisors are captured while they still can be") and still at the university: named
# as a manager in the newest Entra lookup, or the holder of a current account. A supervisor who cannot be confirmed is
# shown on the page and left out of the file. A student with no supervisor gets no other contact.
#
# Where batches are recorded (one record per fact):
#   ledger.delete_notice, ledger.delete_noticesent  the workstation's ledger (data/lifeboat-check.duckdb, DELETE_Notice
#       and DELETE_NoticeSent), copied here by tools/ledger_pg.py. The record of every batch and every send date.
#   site_write.notice_export, site_write.notice_sent  what the site's "Mark as sent" button wrote (2B), only when the
#       site's write path is set up (web/app.py). An inbox: tools/notice.py copies each row into the ledger, once, and the
#       site shows a site row only while the ledger has none for that batch. Nothing here is ever changed or deleted.
# The 30 days start on the send date (3A), never on the export.
NOTICE_WINDOW_DAYS = 7
NOTICE_DAYS = 30
NOTICE_COLUMNS = ["notice_batch_id", "role", "first_name", "last_name", "email", "student_name", "student_email", "agol_account",
                  "entra_status", "items", "groups_owned", "feature_gb", "file_gb", "supervisor_department"]
NOTICE_RULE = ("left Affiliation - student or student:enrolled:* in the {days} days before the Entra lookup of {day}; now in an "
               "Affiliation - affiliate:alumni or formerstudent group; no current group; owns items or groups; not protected; "
               "in no earlier notice batch")
NORM_SQL = r"regexp_replace(lower(trim({x})), '(@[^@\s]+?)_[a-z0-9]+$', '\1')"   # norm() in SQL


def _schema_table(c, name):
    """True when schema.table exists and this session may read it."""
    try:
        if not one(c, "SELECT to_regclass(%s) IS NOT NULL", [name])[0]:
            return False
        one(c, f"SELECT 1 FROM {name} LIMIT 1")
        return True
    except Exception:
        return False


def notice_noticed(c):
    """The accounts already in a notice batch: in the ledger, or in the site's inbox."""
    keys = set()
    for t in ("ledger.delete_notice", "site_write.notice_export"):
        if _schema_table(c, t):
            keys |= {k for (k,) in fetch(c, f"SELECT DISTINCT lower(account_key) FROM {t} WHERE role = 'student'")}
    return keys


def _person_names(c, emails):
    """{email: (first, last)}: the newest name in HIST_PersonNames, else the site's name split at its last space."""
    emails = sorted({e for e in emails if e})
    out = {}
    if emails and has(c, "HIST_PersonNames"):
        for e, first, last, disp in fetch(c, """SELECT DISTINCT ON (lower(email)) lower(email), firstname, lastname, displayname
                                                 FROM hist_personnames WHERE lower(email) = ANY(%s)
                                                 ORDER BY lower(email), lastseen DESC NULLS LAST""", [emails]):
            if (first or "").strip() or (last or "").strip():
                out[e] = ((first or "").strip(), (last or "").strip())
            elif (disp or "").strip():
                f_, _, l_ = disp.strip().rpartition(" ")
                out[e] = (f_, l_) if f_ else (l_, "")
    rest = [e for e in emails if e not in out]
    if rest and has(c, "DASH_Names"):
        for k, name in fetch(c, "SELECT key, name FROM dash_names WHERE key = ANY(%s)", [rest]):
            if (name or "").strip():
                f_, _, l_ = name.strip().rpartition(" ")
                out[k] = (f_, l_) if f_ else (l_, "")
    return out


def notice_due(c, window_days=NOTICE_WINDOW_DAYS):
    """Who is due a 30-day notice now (D-0210), with their supervisors, and the file's rows and batch id. None when the
    tables it needs are not there."""
    for t in ("DASH_Account", "ENTRA_Membership", "ENTRA_Group", "AGOL_EntraID_Status"):
        if not has(c, t):
            return None
    day = one(c, "SELECT MAX(CAST(updated_date AS date)) FROM agol_entraid_status")[0]
    if day is None:
        return None
    norm_key = NORM_SQL.format(x="a.key")
    cands = rows(c, f"""
        WITH mg AS (SELECT m.key, m.last_seen, m.held_now, lower(g.name) AS name, g.current_group
                    FROM entra_membership m JOIN entra_group g ON g.group_id = m.group_id),
        left_ AS (SELECT key, MAX(last_seen) AS last_student FROM mg
                  WHERE NOT held_now AND (name = 'affiliation - student' OR name LIKE 'affiliation - student:enrolled:%%')
                    AND last_seen >= CAST(%s AS date) - CAST(%s AS integer) GROUP BY key),
        now_ AS (SELECT key, bool_or(name LIKE 'affiliation - affiliate:alumni@%%') AS alumni,
                        bool_or(name LIKE 'affiliation - affiliate:formerstudent@%%') AS former,
                        bool_or(COALESCE(current_group, false) OR name LIKE 'affiliation - student:enrolled:%%') AS cur
                 FROM mg WHERE held_now GROUP BY key)
        SELECT a.key, a."user" AS agol_account, {norm_key} AS person_key, lower(trim(COALESCE(a.email, ''))) AS email,
               COALESCE(a.items, 0) AS items, COALESCE(a.groups_owned, 0) AS groups_owned,
               COALESCE(a.feature_gb, 0) AS feature_gb, COALESCE(a.file_gb, 0) AS file_gb, COALESCE(a.protected, '') AS protected,
               CASE WHEN n.alumni THEN 'alumni' ELSE 'former student' END AS entra_status, l.last_student
        FROM left_ l JOIN now_ n ON n.key = l.key JOIN dash_account a ON a.key = l.key
        WHERE (n.alumni OR n.former) AND NOT n.cur
        ORDER BY a.key""", [day, int(window_days)])
    noticed = notice_noticed(c)
    excluded = {"owns_nothing": 0, "protected": 0, "already_noticed": 0}
    due = []
    for x in cands:
        if not (x["items"] > 0 or x["groups_owned"] > 0):
            excluded["owns_nothing"] += 1
        elif x["protected"].strip() not in ("", "None", "false", "False"):
            excluded["protected"] += 1
        elif x["key"].lower() in noticed:
            excluded["already_noticed"] += 1
        else:
            due.append(x)
    # the student's address: the account's, else its key when that is an address (a NetID account)
    for x in due:
        x["student_email"] = x["email"] if "@" in x["email"] else (x["person_key"] if "@" in x["person_key"] else "")
    # the most recent non-empty supervisor, by the account's key, else by its address
    sups = {}
    addrs = sorted({a for x in due for a in (x["person_key"], x["email"]) if a})
    if addrs and has(c, "HIST_Supervisors"):
        for ue, me, dept in fetch(c, """SELECT DISTINCT ON (lower(useremail)) lower(useremail), lower(trim(manageremail)), managerdepartment
                                        FROM hist_supervisors WHERE lower(useremail) = ANY(%s) AND COALESCE(trim(manageremail), '') <> ''
                                        ORDER BY lower(useremail), lastseen DESC NULLS LAST, lower(trim(manageremail))""", [addrs]):
            sups[ue] = (me, dept or "")
    for x in due:
        x["supervisor"], x["supervisor_department"] = sups.get(x["person_key"]) or sups.get(x["email"]) or ("", "")
    # is the supervisor still at the university? (CLAUDE.md: check before notifying them)
    sup_emails = sorted({x["supervisor"] for x in due if x["supervisor"]})
    here = {}
    if sup_emails:
        for (e,) in fetch(c, "SELECT DISTINCT lower(trim(manageremail)) FROM agol_entraid_status WHERE lower(trim(manageremail)) = ANY(%s)",
                          [sup_emails]):
            here.setdefault(e, "named as a manager in the newest Entra lookup")
        for k, e in fetch(c, f"""SELECT {norm_key}, lower(trim(COALESCE(a.email, ''))) FROM dash_account a
                                 WHERE a.classification = 'current' AND ({norm_key} = ANY(%s) OR lower(trim(a.email)) = ANY(%s))""",
                          [sup_emails, sup_emails]):
            for v in (k, e):
                if v in sup_emails:
                    here.setdefault(v, "holds a current account")
    for x in due:
        x["supervisor_check"] = "" if not x["supervisor"] else (here.get(x["supervisor"]) or "not confirmed at the university")
        x["supervisor_confirmed"] = bool(x["supervisor"]) and x["supervisor"] in here
    names = _person_names(c, [x["person_key"] for x in due] + [x["student_email"] for x in due] + sup_emails)
    out = []
    for x in due:
        first, last = names.get(x["person_key"]) or names.get(x["student_email"]) or ("", "")
        x["first_name"], x["last_name"] = first, last
        x["student_name"] = " ".join(p for p in (first, last) if p)
        x["feature_gb"], x["file_gb"] = r(x["feature_gb"]), r(x["file_gb"])
        x["last_student"] = str(x["last_student"])
        base_ = {"student_name": x["student_name"], "student_email": x["student_email"], "agol_account": x["agol_account"],
                 "entra_status": x["entra_status"], "items": x["items"], "groups_owned": x["groups_owned"],
                 "feature_gb": x["feature_gb"], "file_gb": x["file_gb"]}
        out.append({"role": "student", "first_name": first, "last_name": last, "email": x["student_email"], **base_,
                    "supervisor_department": "", "_key": x["key"]})
        if x["supervisor_confirmed"]:
            sf, sl = names.get(x["supervisor"]) or ("", "")
            out.append({"role": "supervisor", "first_name": sf, "last_name": sl, "email": x["supervisor"], **base_,
                        "supervisor_department": x["supervisor_department"], "_key": x["key"]})
        x["supervisor_name"] = " ".join(p for p in (names.get(x["supervisor"]) or ("", "")) if p)
        x.pop("protected", None); x.pop("email", None)
    file_rows = notice_file_rows(out)
    return {"lookup_day": str(day), "window_days": int(window_days), "window_from": str(day - datetime.timedelta(days=int(window_days))),
            "rule": NOTICE_RULE.format(days=int(window_days), day=day), "students": due, "excluded": excluded,
            "candidates": len(cands), "file_rows": file_rows, "batch_id": notice_batch_id(file_rows, day) if file_rows else None,
            "recipients": out}


def notice_cell(v):
    """A value as the file holds it: text, "" for none. The batch id is a hash of these, so a file read back gives the same."""
    if v is None:
        return ""
    if isinstance(v, float):
        return repr(round(v, 3))
    return str(v)


def notice_file_rows(recipients):
    """The file's rows (every value text), students first within each account, in a fixed order; no batch id yet."""
    order = {"student": 0, "supervisor": 1}
    rs = sorted(recipients, key=lambda o: (str(o.get("agol_account", "")).lower(), order.get(o.get("role"), 9), str(o.get("email", ""))))
    return [{k: notice_cell(o.get(k)) for k in NOTICE_COLUMNS if k != "notice_batch_id"} for o in rs]


def notice_batch_id(file_rows, day):
    """N<lookup day>-<8 hex>: a hash of the file's rows, so the same list always gets the same id, and an edited file does
    not match its id."""
    import hashlib
    cols = [k for k in NOTICE_COLUMNS if k != "notice_batch_id"]
    text = "\n".join("\t".join(row.get(k, "") for k in cols) for row in file_rows)
    day = day if isinstance(day, str) else day.isoformat()
    return f"N{day.replace('-', '')}-{hashlib.sha256(text.encode('utf-8')).hexdigest()[:8]}"


def notice_csv(file_rows, batch_id):
    """The file for the CRM: one row per recipient, the batch id on every row. Text, utf-8 with a BOM (Excel)."""
    import csv
    import io
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow(NOTICE_COLUMNS)
    for row in file_rows:
        w.writerow([batch_id] + [row.get(k, "") for k in NOTICE_COLUMNS[1:]])
    return "\ufeff" + buf.getvalue()


def notice_batches(c):
    """Every notice batch: from the ledger, and from the site's inbox while the ledger has no row for it; each with its
    send date and deadline (the send date plus NOTICE_DAYS), from the ledger first."""
    batches, sent = {}, {}
    members = {}
    for t, where in (("ledger.delete_notice", "ledger"), ("site_write.notice_export", "site")):
        if not _schema_table(c, t):
            continue
        cols = columns_in(c, t)
        src = "source" if "source" in cols else f"'{where}'"
        for b in rows(c, f"""SELECT batch_id, MIN(exported_at) AS exported_at, MIN({src}) AS source,
                                    COUNT(*) FILTER (WHERE role = 'student') AS students,
                                    COUNT(*) FILTER (WHERE role = 'supervisor') AS supervisors
                             FROM {t} GROUP BY batch_id"""):
            if b["batch_id"] in batches:
                continue
            batches[b["batch_id"]] = {**b, "exported_at": str(b["exported_at"] or "")[:16], "recorded_in": where}
            members[b["batch_id"]] = rows(c, f"""SELECT role, account_key, recipient_email, entra_status, items FROM {t}
                                                 WHERE batch_id = %s ORDER BY account_key, role, recipient_email""", [b["batch_id"]])
    for t, where in (("ledger.delete_noticesent", "ledger"), ("site_write.notice_sent", "site")):
        if not _schema_table(c, t):
            continue
        for s_ in rows(c, f"SELECT batch_id, sent_on, deadline, recorded_at, recorded_by FROM {t} ORDER BY recorded_at"):
            if s_["batch_id"] not in sent:
                sent[s_["batch_id"]] = {"sent_on": str(s_["sent_on"]), "deadline": str(s_["deadline"]),
                                        "sent_recorded_at": str(s_["recorded_at"] or "")[:16], "sent_recorded_in": where}
    out = []
    for bid, b in batches.items():
        out.append({**b, **sent.get(bid, {"sent_on": "", "deadline": "", "sent_recorded_at": "", "sent_recorded_in": ""}),
                    "members": members.get(bid, [])})
    return sorted(out, key=lambda b: (b["exported_at"], b["batch_id"]), reverse=True)


def notice_batch_state(c, batch_id):
    """(where the batch's recipients are recorded: "ledger", "site" or None, its send: {sent_on, recorded_in} or None)."""
    known = None
    for t, where in (("ledger.delete_notice", "ledger"), ("site_write.notice_export", "site")):
        if not known and _schema_table(c, t) and one(c, f"SELECT 1 FROM {t} WHERE batch_id = %s LIMIT 1", [batch_id]):
            known = where
    for t, where in (("ledger.delete_noticesent", "ledger"), ("site_write.notice_sent", "site")):
        if _schema_table(c, t):
            x = one(c, f"SELECT sent_on FROM {t} WHERE batch_id = %s LIMIT 1", [batch_id])
            if x:
                return known, {"sent_on": str(x[0]), "recorded_in": where}
    return known, None

def columns_in(c, table):
    """The columns of schema.table."""
    s, _, t = table.partition(".")
    return {x for (x,) in fetch(c, "SELECT column_name FROM information_schema.columns WHERE table_schema = %s AND table_name = %s", [s, t])}


def notices(c, named):
    """The Notices page: who is due a 30-day notice, with supervisors, and every batch so far (full edition only)."""
    if not named:
        return None
    due = notice_due(c)
    if due is None:
        return None
    due.pop("recipients", None)
    return {"edition": "full", **due, "notice_days": NOTICE_DAYS, "batches": notice_batches(c),
            **lookups(c, [x["key"] for x in due["students"]] + [x["supervisor"] for x in due["students"]])}


VIEWS = {"dependencies": dependencies, "sweep": sweep, "removals_done": removals_done, "students": students, "base": base,
         "overview": overview, "history": history, "people": people, "review": review, "backup": backup, "credits": credits, "plan": plan,
         "notices": notices}
KEYED_VIEWS = {"account": account, "group": group, "scope": scope, "sweep_items": sweep_items, "plan_items": plan_items}
