"""The dashboard's views, computed from the database: what the website's API answers (web/app.py).

Each view is a function of an open, read-only DuckDB connection (the website's copy, tools/publish_serving_db.py)
and the edition: named=True for the full edition, False for the published one, which never names a person or a
layer. The numbers follow the same rules as the page builder (build_full_dashboard.py), which still embeds every
view in the built pages for reading them offline; a view moved here is checked against the built page.

Only duckdb is needed, so the website does not load pandas for these.
"""
import datetime
import json
import re

FEATURE_LIMIT_GB, ACCOUNT_LIMIT = 500, 15000


def r(x, n=3):
    """GB to 3 decimals (1 MB), so the page can show 0.01 GB (10 MB)."""
    return round(float(x or 0), n)


def q(name):
    return '"' + str(name).replace('"', '""') + '"'


def newest(con, prefix):
    """The newest dated report table, e.g. OrganizationItems_2026_10_21."""
    names = [t for (t,) in con.execute("SELECT table_name FROM information_schema.tables").fetchall()
             if re.fullmatch(re.escape(prefix) + r"\d{4}_\d{2}_\d{2}", t)]
    return max(names) if names else None


def lit(value):
    return "'" + str(value).replace("'", "''") + "'"


def has(con, name):
    return con.execute("SELECT COUNT(*) FROM information_schema.tables WHERE table_name = ?", [name]).fetchone()[0] > 0


def rows(con, sql, params=()):
    cur = con.execute(sql, list(params))
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, row)) for row in cur.fetchall()]


def latest_snapshot(con):
    """(as_of, run_id) of the newest snapshot: the latest run of the newest report date."""
    return con.execute("SELECT as_of, MAX(run_id) FROM SNAP_MemberStatus "
                       "WHERE as_of = (SELECT MAX(as_of) FROM SNAP_MemberStatus) GROUP BY as_of").fetchone()


ITEMS_SQL = ('SELECT "Item ID" AS item_id, "Title" AS title, "Item Type" AS item_type, "Owner" AS owner, '
             'COALESCE("Feature Storage Size", 0) / 1024.0 AS feature_gb, COALESCE("File Storage Size", 0) / 1024.0 AS file_gb, '
             'lower(trim(CAST("In Recycle Bin" AS VARCHAR))) IN (\'yes\', \'true\', \'1\') AS in_bin FROM {items}')


def overview(con, named):
    """The overview: totals against the limits, current accounts, the storage trend, classifications, the
    removal groups, and the recycle bin (left out of every total)."""
    as_of, run_id = latest_snapshot(con)
    items_t, members_t = q(newest(con, "OrganizationItems_")), q(newest(con, "OrganizationMembers_"))
    # a view cannot take parameters: the run is written in as a literal (it comes from the database, quoted anyway)
    con.execute(f"CREATE OR REPLACE TEMP VIEW snap AS SELECT *, lower(trim(username)) AS key FROM SNAP_MemberStatus "
                f"WHERE as_of = DATE '{as_of}' AND run_id = {lit(run_id)}")
    con.execute(f"CREATE OR REPLACE TEMP VIEW items AS {ITEMS_SQL.format(items=items_t)}")

    t = con.execute("SELECT COUNT(*), COUNT(*) FILTER (items > 0) FROM snap").fetchone()
    i = con.execute("SELECT COUNT(*), SUM(feature_gb), SUM(file_gb) FROM items WHERE NOT in_bin").fetchone()
    total = {"accounts": t[0], "owners": t[1], "items": i[0], "feature_gb": r(i[1]), "file_gb": r(i[2])}

    # Current accounts (in Entra with a current affiliation), and how recently accounts signed in.
    c = rows(con, f"""
        WITH m AS (SELECT s.classification = 'current' AS cur, s.login_type, s.items, l.last_login >= CAST(? AS TIMESTAMP) - INTERVAL 90 DAY AS d90,
                          l.last_login >= CAST(? AS TIMESTAMP) - INTERVAL 365 DAY AS d365
                   FROM snap s LEFT JOIN (SELECT lower(trim(Username)) AS key, "Last Login Date" AS last_login FROM {members_t}) l USING (key))
        SELECT COUNT(*) AS members, COUNT(*) FILTER (cur) AS current, COUNT(*) FILTER (cur AND login_type = 'enterprise') AS netid,
               COUNT(*) FILTER (cur AND login_type = 'arcgis') AS arcgis, COUNT(*) FILTER (cur AND items > 0) AS owning,
               COUNT(*) FILTER (d90) AS d90, COUNT(*) FILTER (d90 AND cur) AS d90_current,
               COUNT(*) FILTER (d365) AS d365, COUNT(*) FILTER (d365 AND cur) AS d365_current,
               COUNT(*) FILTER (cur AND d365 IS NOT TRUE) AS current_idle_year FROM m""", [as_of, as_of])[0]

    trend = [{"as_of": str(x["as_of"]), "accounts": x["accounts"], "feature_gb": r(x["feature_gb"]), "file_gb": r(x["file_gb"]),
              "current_accounts": x["current_accounts"], "current_feature_gb": r(x["current_feature_gb"]),
              "departed_feature_gb": r(x["departed_feature_gb"])}
             for x in rows(con, """
        SELECT as_of, COUNT(*) AS accounts, SUM(feature_gb) AS feature_gb, SUM(file_gb) AS file_gb,
               COUNT(*) FILTER (status = 'current') AS current_accounts,
               COALESCE(SUM(feature_gb) FILTER (status = 'current'), 0) AS current_feature_gb,
               COALESCE(SUM(feature_gb) FILTER (status = 'departed'), 0) AS departed_feature_gb
        FROM SNAP_MemberStatus s WHERE run_id = (SELECT MAX(x.run_id) FROM SNAP_MemberStatus x WHERE x.as_of = s.as_of)
        GROUP BY as_of ORDER BY as_of""")]

    classes = [{**x, "feature_gb": r(x["feature_gb"]), "file_gb": r(x["file_gb"])} for x in rows(con, """
        SELECT classification, COUNT(*) AS accounts, COUNT(*) FILTER (items > 0) AS owners, CAST(SUM(items) AS BIGINT) AS items,
               SUM(feature_gb) AS feature_gb, SUM(file_gb) AS file_gb
        FROM snap WHERE classification IS NOT NULL GROUP BY classification ORDER BY classification""")]

    removal = [] if not has(con, "SNAP_RemovalSummary") else [
        {**x, "feature_gb": r(x["feature_gb"]), "file_gb": r(x["file_gb"])} for x in rows(con, """
        SELECT "group", users, items, feature_gb, file_gb FROM SNAP_RemovalSummary WHERE run_id = ? ORDER BY "group" """, [run_id])]

    b = con.execute("SELECT COUNT(*), SUM(feature_gb), SUM(file_gb), COUNT(DISTINCT lower(trim(owner))) FROM items WHERE in_bin").fetchone()
    binned = rows(con, """
        SELECT i.item_id, i.title, i.item_type, i.owner, COALESCE(s.unit, 'Unit unknown') AS unit, s.sub_unit, s.status, i.feature_gb, i.file_gb
        FROM items i LEFT JOIN snap s ON s.key = lower(trim(i.owner)) WHERE i.in_bin
        ORDER BY i.feature_gb DESC, i.item_id LIMIT 200""")
    recycle_bin = {"items": b[0], "feature_gb": r(b[1]), "file_gb": r(b[2]), "owners": b[3],
                   "list": [{"title": x["title"] if named else f'{x["item_type"]} #{n + 1}', "id": x["item_id"] if named else "",
                             "type": x["item_type"], "owner": x["owner"] if named else "", "unit": x["unit"],
                             # the published edition gives the department only of current members
                             "sub_unit": (x["sub_unit"] or "") if named or x["status"] == "current" else "",
                             "feature_gb": r(x["feature_gb"]), "file_gb": r(x["file_gb"])} for n, x in enumerate(binned)]}

    return {"edition": "full" if named else "published", "as_of": str(as_of), "run_id": run_id,
            "limits": {"feature_gb": FEATURE_LIMIT_GB, "accounts": ACCOUNT_LIMIT}, "total": total, "current_accounts": c,
            "trend": trend, "classes": classes, "removal": removal, "recycle_bin": recycle_bin}


def norm(v):
    """An account or email as the name tables key it: lower case, without AGOL's _suffix (as the builder's norm)."""
    return re.sub(r"(@[^@\s]+?)_[a-z0-9]+$", r"\1", (v or "").strip().lower())


ITEM_COLUMNS = ["item_id", "title", "item_type", "feature_gb", "file_gb", "share", "last_viewed", "created"]


def account(con, named, key):
    """One account's page (full edition only): details, items (largest first, up to 250), the same person's other
    accounts, and the names, ArcGIS-login owners and people the page shows for them. None if there is no such account."""
    if not named or not has(con, "DASH_Account"):
        return None
    key = (key or "").strip().lower()
    found = rows(con, "SELECT * FROM DASH_Account WHERE key = ?", [key])
    if not found:
        return None
    a = found[0]
    items = [[x[c] for c in ITEM_COLUMNS] for x in rows(con, "SELECT * FROM DASH_AccountItems WHERE key = ? ORDER BY n", [key])]
    others = rows(con, "SELECT * FROM DASH_Account WHERE person = ? AND key <> ? ORDER BY feature_gb DESC, key", [a["person"], key]) if a["person"] else []
    # its Entra groups, held now and lost, with the lookups that first and last had them (kubernetes-config#234)
    groups = [[g["group_id"], g["name"], bool(g["current_group"]), str(g["first_seen"] or ""), str(g["last_seen"] or ""), bool(g["held_now"])]
              for g in rows(con, """SELECT m.group_id, g.name, COALESCE(g.current_group, false) AS current_group, m.first_seen, m.last_seen, m.held_now
                                    FROM ENTRA_Membership m LEFT JOIN ENTRA_Group g USING (group_id) WHERE m.key = ?
                                    ORDER BY m.held_now DESC, current_group DESC, g.name IS NULL, lower(g.name), m.group_id""", [key])]         if has(con, "ENTRA_Membership") else None
    # its job details from Entra, every value with the lookups that first and last saw it (kubernetes-config#252)
    details = [[d["Field"], d["Value"], str(d["FirstSeen"]), str(d["LastSeen"])] for d in rows(con, """SELECT Field, Value, FirstSeen, LastSeen
        FROM HIST_EntraUserDetails WHERE Username = ? ORDER BY Field, LastSeen DESC, FirstSeen DESC""", [key])] if has(con, "HIST_EntraUserDetails") else None
    # what the ledger did to this account and its content (kubernetes-config#239): each live or undo run, with its set's
    # operation and reason
    ledger = None
    if has(con, "DELETE_Action") and has(con, "DELETE_Set"):
        op = "COALESCE(s.operation, 'delete')" if "operation" in columns_of(con, "DELETE_Set") else "'delete'"
        ledger = [{k: (str(v)[:16] if k == "at" else v) for k, v in x.items()} for x in rows(con, f"""
            SELECT a.set_id, {op} AS operation, s.reason_code, s.reason_text, a.run_id, a.phase, MIN(a.acted_at) AS "at", a.result,
                   COUNT(*) FILTER (WHERE a.target_kind = 'item') AS items, bool_or(a.target_kind = 'account') AS account
            FROM DELETE_Action a JOIN DELETE_Set s USING (set_id)
            WHERE a.phase IN ('live', 'deprecate', 'undo') AND (lower(a.owner) = ? OR lower(a.target_id) = ?)
            GROUP BY ALL ORDER BY "at" DESC""", [key, key])]
    return {"key": key, "account": {k: v for k, v in a.items() if k != "key"}, "items": items, "entra_groups": groups, "entra_details": details, "ledger": ledger,
            "others": [[o["key"], {k: v for k, v in o.items() if k != "key"}] for o in others],
            **lookups(con, [a["user"], a["supervisor"], *(o["user"] for o in others), *(x[0] for x in items)])}


ITEM_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_LIFEBOAT = {"key": None, "flags": {}}


def lifeboat_flags(con, ids):
    """{item id: [state, date checked]} for the items among ids that the Lifeboat sweep has checked (Dan, 7 December
    2026: a flag beside every item saying whether its backup is confirmed). state: confirmed (every test passed),
    failed (in the Lifeboat, a test failed) or missing (not in the Lifeboat); an item not here is not checked yet.
    LIFEBOAT_Latest (tools/publish_serving_db.py) is read whole once per published copy, and kept."""
    if not has(con, "LIFEBOAT_Latest"):
        return {}
    key = con.execute("SELECT COUNT(*), MAX(checked_at) FROM LIFEBOAT_Latest").fetchone()
    if key != _LIFEBOAT["key"]:
        # [state, date checked, and the account holding it in the Lifeboat when that is not its owner (7 Dec 2026)]
        sub = ("CASE WHEN owner_substituted THEN lifeboat_owner ELSE '' END"
               if "owner_substituted" in {c_[0] for c_ in con.execute("DESCRIBE LIFEBOAT_Latest").fetchall()} else "''")
        _LIFEBOAT["flags"] = {i: [s_, str(d)[:10], o_] for i, s_, d, o_ in con.execute(f"SELECT item_id, state, checked_at, {sub} FROM LIFEBOAT_Latest").fetchall()}
        _LIFEBOAT["key"] = key
    return {i: _LIFEBOAT["flags"][i] for i in ids if i in _LIFEBOAT["flags"]}


_HELD = {"key": None, "held": {}}


def held_flags(con, ids):
    """{account: why} for the accounts among ids that are held (agol_db.held_accounts: affiliate or member only in
    Entra), computed once per published copy."""
    if not has(con, "ENTRA_Membership"):
        return {}
    key = con.execute("SELECT COUNT(*), MAX(last_seen) FROM ENTRA_Membership").fetchone()
    if key != _HELD["key"]:
        from entra_hold import held_accounts
        by = {}   # ids reach here through norm(), without AGOL's _suffix; the page asks by the full account key
        for k, why in held_accounts(con).items():
            by.setdefault(norm(k), {})[k] = why
        _HELD["held"], _HELD["key"] = by, key
    return {k: why for i in ids for k, why in _HELD["held"].get(i, {}).items()}


def lookups(con, ids):
    """For the accounts and people a view shows (full edition): their names, the owners of ArcGIS logins, and which
    person each account belongs to, with how many accounts that person has. The page names people from these."""
    # The tables are small (some 16,000 names), and passing thousands of keys into a query is far slower than
    # reading a table whole (16 s against 0.02 s for the history's 14,700), so they are read whole and picked here.
    ids = {norm(x) for x in ids if x}
    item_ids = {x for x in ids if ITEM_ID_RE.match(x)}
    pick = lambda table, col: {k: v for k, v in con.execute(f"SELECT key, {col} FROM {table}").fetchall() if k in ids}
    person_of = {k: (p, n) for k, p, n in con.execute("SELECT key, person, accounts FROM DASH_PersonOf").fetchall() if k in ids}
    # each person's unit and department or major, shown under their name everywhere (Dan, 22 October 2026); for an
    # id with several accounts, the one that has a department wins
    places = {}
    # and the date the account joined, shown for accounts that joined after the last Entra lookup (8 November 2026;
    # a database built before then has no column for it)
    joined = "joined" if "joined" in {r_[0] for r_ in con.execute("DESCRIBE DASH_Account").fetchall()} else "''"
    for k, unit, sub, login, since in con.execute(f"SELECT key, unit, sub_unit, last_login, {joined} FROM DASH_Account").fetchall():
        k = norm(k)
        if k in ids and (k not in places or (sub and not places[k][1])):
            places[k] = [unit or "", sub or "", login or "", since or ""]   # and the last sign-in (Dan, 22 October 2026)
    return {"names": pick("DASH_Names", "name"), "accounts": pick("DASH_ArcgisLogins", "email"),
            "person_of": {k: p for k, (p, _) in person_of.items()}, "person_n": {p: n for p, n in person_of.values()},
            "places": places, "lifeboat": lifeboat_flags(con, item_ids),
            "held": held_flags(con, ids)}


def lookups_in(con, text):
    """lookups() for every account or email that appears in a view's data (as the builder finds who a page shows)."""
    return lookups(con, re.findall(r"[a-z0-9._%+-]+@[a-z0-9._-]+|[a-z0-9._-]{3,}", text.lower()))


def stored_view(con, named, view):
    """A view the page takes whole, as the builder made it for this edition (DASH_ViewData)."""
    edition = "full" if named else "published"
    found = con.execute("SELECT data FROM DASH_ViewData WHERE edition = ? AND view = ?", [edition, view]).fetchone() if has(con, "DASH_ViewData") else None
    if not found:
        return None
    return {"edition": edition, view: json.loads(found[0]), **(lookups_in(con, found[0]) if named else {})}


def history(con, named):
    """Each member's state on every snapshot date (stored only when it changed), for the Changes page."""
    return stored_view(con, named, "history")


def people(con, named):
    """People with more than one account (the Multi-Account Holders page)."""
    return stored_view(con, named, "people")


def runs(con):
    """The most recent runs, read when asked (the list built with the dashboards is taken while that run is still
    going, so it would show it as running): the same fields and text form as the builder's."""
    text = lambda v: "" if v is None else str(v)
    return [{"run_id": r, "kind": k, "status": s, "started_at": text(a), "finished_at": text(f)} for r, k, s, a, f in con.execute(
        "SELECT run_id, kind, status, started_at, finished_at FROM RUNS ORDER BY started_at DESC LIMIT 25").fetchall()]


def base(con, named):
    """What every page needs as it opens: the small sections (totals, units, top items and owners, runs, ...) and
    the index of college, department and degree views (without their tables)."""
    found = stored_view(con, named, "base")
    if found and has(con, "RUNS"):
        found["base"]["runs"] = runs(con)
    return found


def review(con, named):
    """The Review page: current members' storage, the accounts that own nothing, and the list."""
    return stored_view(con, named, "review")


def scope(con, named, key):
    """One college, department or degree view, with its tables (largest layers and owners, trend, ...)."""
    edition = "full" if named else "published"
    found = con.execute("SELECT data FROM DASH_Scope WHERE edition = ? AND key = ?", [edition, key]).fetchone() if has(con, "DASH_Scope") else None
    if not found:
        return None
    return {"edition": edition, "scope": json.loads(found[0]), **(lookups_in(con, found[0]) if named else {})}


# which accounts each row of the removal table lists (the same rules as the page's groupMatcher)
GROUP_RULES = [("1.", lambda g, items: g.startswith("1.")), ("2.", lambda g, items: g.startswith("2.")),
               ("3.|empty", lambda g, items: g.startswith("3.") and items == 0), ("3.", lambda g, items: g.startswith("3.") and items > 0),
               ("kept", lambda g, items: g.startswith("Kept")), ("review: admin", lambda g, items: g.startswith("Review: admin")),
               ("review: empty", lambda g, items: g.startswith("Review: empty")), ("not yet", lambda g, items: g.startswith("Not yet"))]


def group(con, named, key):
    """The accounts of one removal group (full edition only), largest feature storage first."""
    if not named or not has(con, "DASH_GroupList"):
        return None
    label = key
    low = (label or "").lower()
    rule = next((f for prefix, f in GROUP_RULES if low.startswith(prefix.split("|")[0]) and ("|" not in prefix or prefix.split("|")[1] in low)), None)
    if rule is None:
        return None
    found = [x for x in rows(con, "SELECT * FROM DASH_GroupList ORDER BY feature_gb DESC, items DESC, user") if rule(x["rgroup"] or "", x["items"])]
    return {"edition": "full", "group": label, "rows": found, **lookups(con, [x["user"] for x in found] + [x["supervisor"] for x in found])}


def search(con, named, q, limit=25):
    """People matching q (part of a name, NetID, account name or email), best matches first: an exact match, then
    names or accounts starting with it, then containing it (Dan, 22 October 2026). Full edition only."""
    q = (q or "").strip().lower()
    if not named or len(q) < 2 or not has(con, "DASH_Account"):
        return None
    names = dict(con.execute("SELECT key, name FROM DASH_Names").fetchall())
    found = []
    for k, user, email, person, login, cls, proj, unit, sub, last, items, fgb in con.execute(
            "SELECT key, user, email, person, login, classification, projected, unit, sub_unit, last_login, items, feature_gb FROM DASH_Account").fetchall():
        name = names.get(norm(k)) or names.get(norm(email)) or ""
        fields = [x.lower() for x in (name, user or "", email or "", person or "") if x]
        if not any(q in f_ for f_ in fields):
            continue
        rank = 0 if any(f_ == q for f_ in fields) else 1 if any(f_.startswith(q) or any(w.startswith(q) for w in f_.split()) for f_ in fields) else 2
        found.append((rank, -(fgb or 0), {"key": k, "user": user, "name": name, "email": email or "", "login": login, "classification": cls,
                                          "projected": proj, "unit": unit, "sub_unit": sub or "", "last_login": last or "", "items": items,
                                          "feature_gb": r(fgb)}))
    found.sort(key=lambda x: (x[0], x[1]))
    return {"edition": "full", "q": q, "count": len(found), "people": [x[2] for x in found[:limit]]}


CONTACT_COLUMNS = ["name", "email", "affiliation", "all_affiliations", "title", "department_or_major", "unit", "college",
                   "accounts", "account_count", "items", "feature_gb", "file_gb", "last_sign_in"]


def contacts(con, named, affiliations=(), owners=False):
    """Current people, one row each, for a message to ArcGIS Online users (Dan, 5 November 2026). affiliations: keep
    only these main affiliations (none: all); owners: only people who own content. Full edition only."""
    if not named or not has(con, "DASH_Contact"):
        return None
    where, params = ["1=1"], []
    if affiliations:
        where.append("affiliation IN (SELECT UNNEST(?))")
        params.append(list(affiliations))
    if owners:
        where.append("items > 0")
    cols = ", ".join(f'"{c_}"' for c_ in CONTACT_COLUMNS)
    rows_ = con.execute(f"SELECT {cols} FROM DASH_Contact WHERE {' AND '.join(where)} ORDER BY affiliation, name, email", params).fetchall()
    summary = con.execute("SELECT affiliation, COUNT(*), COUNT(*) FILTER (items > 0) FROM DASH_Contact GROUP BY 1 ORDER BY 2 DESC").fetchall()
    return {"columns": CONTACT_COLUMNS, "rows": rows_, "summary": [{"affiliation": a or "", "people": p_, "owners": o_} for a, p_, o_ in summary]}


SELECTION_DATES = {"created": "created", "modified": "modified", "viewed": "last_viewed"}
SELECTION_LIMIT = 50000


def selection(con, named, date="created", year_from=None, year_to=None, tiers=(), never=False):
    """Layers for proposed deletion by period (Proposed removals; Dan, 22 October 2026). date: which date puts a
    layer in the period (created, modified or viewed). Answers, for the period: each tier's layers, people and GB,
    and, for the tiers asked for, the people with their layers in it (largest first). never: with date=viewed,
    also layers never viewed. Full edition only; the site never deletes anything (the CSV made from this is a
    proposal for review)."""
    if not named or not has(con, "DASH_Item"):
        return None
    col = SELECTION_DATES.get(date)
    if not col:
        return None
    lo, hi = con.execute(f"SELECT MIN(year({col})), MAX(year({col})) FROM DASH_Item").fetchone()
    year_from, year_to = int(year_from or lo), int(year_to or hi)
    period = f"((year(i.{col}) BETWEEN {year_from} AND {year_to})" + (f" OR i.{col} IS NULL)" if never and col == "last_viewed" else ")")
    summary = [{"tier": tr or "", "layers": n_, "people": p_, "feature_gb": r(f_), "file_gb": r(fi_)} for tr, n_, p_, f_, fi_ in con.execute(
        f"SELECT tier, COUNT(*), COUNT(DISTINCT key), SUM(feature_gb), SUM(file_gb) FROM DASH_Item i WHERE {period} GROUP BY tier ORDER BY tier").fetchall()]
    out = {"edition": "full", "date": date, "from": year_from, "to": year_to, "never": bool(never and col == "last_viewed"),
           "years": [lo, hi], "tiers": summary, "people": [], "too_many": False, "limit": SELECTION_LIMIT}
    tiers = [x for x in tiers if x]
    if not tiers:
        return out
    chosen = sum(s["layers"] for s in summary if s["tier"] in tiers)
    if chosen > SELECTION_LIMIT:
        out["too_many"] = True
        return out
    rows_ = con.execute(f"""
        SELECT i.key, i.item_id, i.title, i.item_type, i.created, i.modified, i.last_viewed, i.feature_gb, i.file_gb, i.share, i.tier,
               a.user, a.email, a.login, a.classification, a.projected, a.unit, a.sub_unit, a.supervisor, a.protected
        FROM DASH_Item i JOIN DASH_Account a ON a.key = i.key
        WHERE {period} AND i.tier IN (SELECT UNNEST(?)) ORDER BY i.key, i.feature_gb DESC""", [tiers]).fetchall()
    people = {}
    text = lambda v: "" if v is None else str(v)
    for (k, iid, title, typ, cr, mo, vw, fg, fi, share, tier, user, email, login, cls, proj, unit, sub, supv, prot) in rows_:
        p_ = people.setdefault(k, {"key": k, "user": user, "email": email or "", "login": login, "classification": cls, "projected": proj,
                                   "protected": prot or "",
                                   "tier": tier, "unit": unit, "sub_unit": sub or "", "supervisor": supv or "", "feature_gb": 0.0, "file_gb": 0.0, "items": []})
        p_["items"].append([iid, title, typ, text(cr), text(mo), text(vw), r(fg), r(fi), share or ""])
        p_["feature_gb"] += fg or 0
        p_["file_gb"] += fi or 0
    out["people"] = sorted(({**p_, "feature_gb": r(p_["feature_gb"]), "file_gb": r(p_["file_gb"])} for p_ in people.values()),
                           key=lambda p_: -(p_["feature_gb"] + p_["file_gb"]))
    out.update(lookups(con, [p_["user"] for p_ in out["people"]] + [p_["supervisor"] for p_ in out["people"]]
                       + [x[0] for p_ in out["people"] for x in p_["items"]]))
    return out


BACKUP_TESTS = ["found", "type", "owner", "sharing", "groups", "structure", "counts", "files", "dependencies", "usable", "unchanged"]


def backup(con, named):
    """The backup review page (Dan, 8 November 2026): each checked item's Lifeboat check (tools/lifeboat_check.py,
    the newest check of each item), and what a decision to delete it weighs: its owner and their status, whom it is
    shared with (the organization, the public, groups and their members, with their statuses), the items it uses
    and the checked items that use it, and its warnings. Full edition only. A proposal page: the site deletes nothing.

    Each item gets a standing, in this order:
      backup failed        a test failed: kept, never offered for deletion until a new check passes
      year not restored    created in a year not on the reviewed list of restored years: never offered
      in use               someone current can still use it: the owner is current, it is shared with the organization
                           or the public, or a group it is shared with has a current member
      no current users     backed up, and nobody current can use it (Dan: then nobody, an instructor included, is
                           still using it)
    """
    if not named or not has(con, "LIFEBOAT_Check"):
        return None
    checks = rows(con, "SELECT * FROM LIFEBOAT_Check QUALIFY ROW_NUMBER() OVER (PARTITION BY item_id ORDER BY checked_at DESC) = 1 "
                       "ORDER BY backup_year, title, item_id")
    years = {}
    if has(con, "LIFEBOAT_RestoredYears"):   # the newest export's list
        years = {y: [o, w] for y, o, w in con.execute("SELECT year, restored_on, said_by FROM LIFEBOAT_RestoredYears "
                                                     "WHERE exported_at = (SELECT MAX(exported_at) FROM LIFEBOAT_RestoredYears)").fetchall()}
    groups = {}
    if has(con, "AGOL_Group"):
        for g in rows(con, "SELECT * FROM AGOL_Group QUALIFY ROW_NUMBER() OVER (PARTITION BY group_id ORDER BY read_at DESC) = 1"):
            groups[g["group_id"]] = {**g, "members": json.loads(g["members"] or "null") or []}
    acct = {}
    if has(con, "DASH_Account"):
        for k, cls, proj, prot, supv in con.execute("SELECT key, classification, projected, protected, supervisor FROM DASH_Account").fetchall():
            acct[norm(k)] = {"classification": cls, "projected": proj, "protected": prot or "", "supervisor": supv or ""}
    status = lambda u: acct.get(norm(u), {}).get("classification") or "not a member"
    sizes = {}
    if has(con, "DASH_Item"):
        ids = [c["item_id"] for c in checks]
        for iid, fg, fi, vw in con.execute("SELECT item_id, feature_gb, file_gb, last_viewed FROM DASH_Item WHERE item_id IN (SELECT UNNEST(?))", [ids]).fetchall():
            sizes[iid] = [r(fg), r(fi), "" if vw is None else str(vw)]
    titles = {c["item_id"]: c["title"] for c in checks}
    items_t = newest(con, "OrganizationItems_")
    deps = {c["item_id"]: (json.loads(c["detail"] or "{}").get("depends_on") or []) for c in checks}
    wanted = sorted({d for ds in deps.values() for d in ds} - set(titles))
    if items_t and wanted:
        titles.update(dict(con.execute(f'SELECT "Item ID", "Title" FROM {q(items_t)} WHERE "Item ID" IN (SELECT UNNEST(?))', [wanted]).fetchall()))
    used_by = {}
    for iid, ds in deps.items():
        for d in ds:
            used_by.setdefault(d, []).append(iid)
    # The sweep's progress by creation year (7 December 2026): items in the newest ArcGIS Online report, and each one's
    # latest check. Only items of restored years are listed one by one (the others are never offered, and every year
    # listed would be some 170,000 items); every year is counted.
    coverage = {}
    if items_t:
        for y, n_ in con.execute(f'SELECT year(CAST("Date Created" AS TIMESTAMP)), COUNT(*) FROM {q(items_t)} GROUP BY 1').fetchall():
            if y is not None:
                coverage[int(y)] = {"year": int(y), "items": n_, "checked": 0, "passed": 0, "failed": 0, "not_in_lifeboat": 0, "last": ""}
    for c in checks:
        y = int(c["backup_year"])
        v = coverage.setdefault(y, {"year": y, "items": 0, "checked": 0, "passed": 0, "failed": 0, "not_in_lifeboat": 0, "last": ""})
        v["checked"] += 1
        if c["passed"]:
            v["passed"] += 1
        elif c.get("found") is False:
            v["not_in_lifeboat"] += 1
        else:
            v["failed"] += 1
        v["last"] = max(v["last"], str(c["checked_at"] or ""))
    for v in coverage.values():
        v["restored"] = v["year"] in years
    out, people = [], set()
    for c in checks:
        if c["backup_year"] not in years:
            continue
        detail = json.loads(c["detail"] or "{}")
        gids = json.loads(c["group_ids"]) if c.get("group_ids") else []
        glist = []
        for gid in gids:
            g = groups.get(gid) or {}
            members = [[m, status(m)] for m in g.get("members", [])]
            people.update(m for m, _ in members)
            glist.append({"id": gid, "title": g.get("title") or gid, "owner": g.get("owner") or "", "access": g.get("access") or "",
                          "members": members, "current": sum(1 for _, s_ in members if s_ == "current")})
        owner = c["item_owner"] or ""
        people.add(owner)
        o = acct.get(norm(owner), {})
        if o.get("supervisor"):
            people.add(o["supervisor"])
        current_users = (["the owner"] if status(owner) == "current" else []) \
            + ([f"everyone in the organization ({c['access']})"] if c.get("access") in ("org", "public") else []) \
            + [f"{g['current']} current member{'s' if g['current'] != 1 else ''} of {g['title']}" for g in glist if g["current"]]
        if not c["passed"]:
            standing = "backup failed"
        elif c["backup_year"] not in years:
            standing = "year not restored"
        elif current_users or not c.get("access"):   # sharing not recorded (a check before version 6): not offered
            standing = "in use"
        else:
            standing = "no current users"
        out.append({"item_id": c["item_id"], "title": c["title"], "item_type": c["item_type"], "year": c["backup_year"],
                    "created": str(c["created"] or ""), "modified": str(c["modified"] or ""), "checked_at": str(c["checked_at"] or ""),
                    "owner": owner, "owner_status": status(owner), "owner_projected": o.get("projected") or "",
                    "owner_protected": o.get("protected") or "", "supervisor": o.get("supervisor") or "",
                    "access": c.get("access") or "", "groups": glist, "current_users": current_users,
                    "tests": {t: c.get(t) for t in BACKUP_TESTS}, "passed": bool(c["passed"]), "failed_tests": c["failed_tests"] or "",
                    "detail": {k: v for k, v in detail.items() if k != "depends_on"},
                    "warnings": [w for w in (c["warnings"] or "").split("; ") if w],
                    "depends_on": [[d, titles.get(d, "")] for d in deps[c["item_id"]]],
                    "used_by": [[u, titles.get(u, "")] for u in used_by.get(c["item_id"], [])],
                    "size": sizes.get(c["item_id"], [0, 0, ""]), "standing": standing})
    runs_ = rows(con, "SELECT run_id, \"at\", from_year, to_year, items, passed, seconds FROM LIFEBOAT_Runs ORDER BY \"at\" DESC LIMIT 1") if has(con, "LIFEBOAT_Runs") else []
    return {"edition": "full", "items": out, "coverage": sorted(coverage.values(), key=lambda v: v["year"]),
            "restored_years": {str(k): v for k, v in years.items()},
            "last_run": {k: str(v) for k, v in runs_[0].items()} if runs_ else None,
            **lookups(con, list(people) + [c["item_id"] for c in checks] + [d for ds in deps.values() for d in ds])}


STUDENT_FIELDS = ["username", "dir_classification", "dir_classification_name", "dir_affiliation", "dir_major", "dir_major_name",
                  "dir_college", "major_department", "dir_department", "dir_degree_awarded", "entra_status", "entra_department", "classification",
                  "items", "feature_gb"]


def students(con, named):
    """The students page (Dan, 7 December 2026: capture students every day through graduation, to know who went from
    current student to another status; department and major as separate columns, as the GIS Day lookup has them).
    Each capture day is a run's own date (the last run of the day), from the directory and Entra fields kept on every
    snapshot since 7 December 2026: how many members were students that day, every change from a student's state on
    one capture day to the next (STUDENT_CHANGES), and the students of the latest day. Full edition only."""
    if not named or "dir_found" not in {r_[0] for r_ in con.execute("DESCRIBE SNAP_MemberStatus").fetchall()}:
        return None
    con.execute("""CREATE OR REPLACE TEMP VIEW stu_days AS
        SELECT s.*, CAST(strptime(left(s.run_id, 8), '%Y%m%d') AS DATE) AS captured_on FROM SNAP_MemberStatus s
        WHERE s.dir_found IS NOT NULL
        QUALIFY s.run_id = MAX(s.run_id) OVER (PARTITION BY CAST(strptime(left(s.run_id, 8), '%Y%m%d') AS DATE))""")
    days = [{"day": str(d["day"]), "members": d["members"], "students": d["students"], "found": d["found"]} for d in rows(con, """
        SELECT captured_on AS day, COUNT(*) AS members, COUNT(*) FILTER (COALESCE(dir_classification, '') <> '') AS students,
               COUNT(*) FILTER (dir_found = 'found') AS found
        FROM stu_days GROUP BY captured_on ORDER BY captured_on""")]
    latest = days[-1]["day"] if days else None
    changes = [{k: (str(v) if k in ("changed_after", "changed_by") else v) for k, v in c.items()}
               for c in rows(con, "SELECT * EXCLUDE (run_id) FROM STUDENT_CHANGES ORDER BY changed_by DESC, username")]
    have = {r_[0] for r_ in con.execute("DESCRIBE SNAP_MemberStatus").fetchall()}   # major_department: from the 8 December 2026 run on
    fields = [f if f in have else f"'' AS {f}" for f in STUDENT_FIELDS]
    current = rows(con, f"SELECT {', '.join(fields)} FROM stu_days WHERE captured_on = CAST(? AS DATE) "
                        "AND COALESCE(dir_classification, '') <> '' ORDER BY dir_college, dir_major, username", [latest]) if latest else []
    for x in current:
        x["feature_gb"] = r(x["feature_gb"])
    return {"edition": "full", "days": days, "latest": latest, "changes": changes, "students": current,
            **lookups(con, [c["username"] for c in changes])}



# Every account and every item, to sort, filter and review (Dan, 7 December 2026: "display the actual accounts on the
# account page", "the actual content on the content page", "sort the users and the content to review them"). Sorted,
# filtered and paged here, as there are some 13,000 accounts and 150,000 items; the CSV holds every matching row.
# The sign-in and view periods are the Accounts and Content pages' own (build_full_dashboard.py), counted from the
# newest snapshot's date, so a count on those pages and the list it opens agree.
LIST_PAGE = 100
LOGIN_PERIODS = [(90, "within 90 days"), (365, "90 days - 1 year"), (730, "1-2 years"), (10 ** 6, "over 2 years")]
VIEW_PERIODS = [(365, "within 1 year"), (730, "1-2 years"), (1825, "2-5 years"), (10 ** 6, "over 5 years")]
# sort name -> an expression on the listing's own columns
ACCOUNT_SORTS = {"feature_gb": "feature_gb", "user": "lower(user)", "name": "lower(name)", "classification": "classification",
                 "login": "login", "role": "role", "unit": "unit", "sub_unit": "sub_unit", "last_login": "TRY_CAST(last_login AS DATE)",
                 "joined": "TRY_CAST(joined AS DATE)", "items": "items", "file_gb": "file_gb", "groups_owned": "groups_owned",
                 "projected": "projected", "group": '"group"', "lb_share": "lb_share", "lb_backed": "lb_backed",
                 "lb_not_ready": "lb_not_ready", "lb_backed_gb": "lb_backed_gb"}
# each account's Lifeboat progress (7 December 2026, issue #229): a safe test delete needs every one of its items backed up
ACCOUNT_LIFEBOAT = {"every item backed up": "b.lb_items > 0 AND b.lb_backed = b.lb_items",
                    "some backed up": "b.lb_backed > 0 AND b.lb_backed < b.lb_items",
                    "none backed up": "b.lb_items > 0 AND COALESCE(b.lb_backed, 0) = 0", "no items": "COALESCE(b.lb_items, 0) = 0"}
ITEM_SORTS = {"feature_gb": "feature_gb", "title": "lower(title)", "item_type": "item_type", "owner": "lower(owner)",
              "owner_status": "owner_status", "created": "created", "modified": "modified", "last_viewed": "last_viewed",
              "file_gb": "file_gb", "share": "share", "tier": "tier", "lifeboat": "lifeboat"}


def _period(expr, as_of, edges, never):
    """The CASE that puts a date in its period, as build_full_dashboard.bucket_days does."""
    days = f"date_diff('day', {expr}, DATE '{as_of}')"
    whens = " ".join(f"WHEN {days} <= {limit} THEN '{label}'" for limit, label in edges[:-1])
    return f"CASE WHEN {expr} IS NULL THEN '{never}' {whens} ELSE '{edges[-1][1]}' END"


def _listing(con, base, params, sorts, sort, desc, offset, csv_out, tie):
    """(total, rows) of a listing: one page of LIST_PAGE, or every row for the CSV."""
    order = sorts.get(sort) or next(iter(sorts.values()))
    sql = f"SELECT * FROM ({base}) ORDER BY {order} {'DESC' if desc else 'ASC'} NULLS LAST, {tie}"
    total = con.execute(f"SELECT COUNT(*) FROM ({base})", params).fetchone()[0]
    if not csv_out:
        sql += f" LIMIT {LIST_PAGE} OFFSET {max(0, int(offset or 0))}"
    return total, rows(con, sql, params)


def _facet(con, table, col):
    return [x for (x,) in con.execute(f'SELECT DISTINCT {col} FROM {table} WHERE {col} IS NOT NULL ORDER BY 1').fetchall()]


def account_list(con, named, q="", classification="", login="", signin="", role="", owns="", projected="", lifeboat="",
                 sort="feature_gb", desc=True, offset=0, csv_out=False, egroup="", egroup_state="", groups=""):
    """Every account (full edition only), filtered and sorted: name, NetID, account or email (q), Entra classification,
    login type, last sign-in period, role, owns content (yes/no), projected status, and how many of its items have a
    confirmed Lifeboat backup (lifeboat: one of ACCOUNT_LIFEBOAT)."""
    if not named or not has(con, "DASH_Account"):
        return None
    as_of = latest_snapshot(con)[0]
    period = _period("TRY_CAST(a.last_login AS DATE)", as_of, LOGIN_PERIODS, "never logged in")
    where, params = ["TRUE"], []
    if q:
        where.append("(lower(a.user) LIKE ? OR lower(COALESCE(a.email, '')) LIKE ? OR lower(COALESCE(a.person, '')) LIKE ? "
                     "OR lower(COALESCE(n.name, '')) LIKE ?)")
        params += [f"%{q.lower()}%"] * 4
    for col, v in (("a.classification", classification), ("a.login", login), ("a.role", role), ("a.projected", projected)):
        if v:
            where.append(f"{col} = ?")
            params.append(v)
    if signin.isdigit():   # a calendar year (Dan, 7 December 2026: "all accounts who last signed in in 2014")
        where.append("year(TRY_CAST(a.last_login AS DATE)) = ?")
        params.append(int(signin))
    elif signin:
        where.append(f"({period}) = ?")
        params.append(signin)
    if owns in ("yes", "no"):
        where.append("COALESCE(a.items, 0) > 0" if owns == "yes" else "COALESCE(a.items, 0) = 0")
    if groups in ("yes", "no"):   # owns groups (Dan, 7 December 2026): an account that owns groups needs them dealt with first
        where.append("COALESCE(a.groups_owned, 0) > 0" if groups == "yes" else "COALESCE(a.groups_owned, 0) = 0")
    if lifeboat in ACCOUNT_LIFEBOAT:
        where.append(ACCOUNT_LIFEBOAT[lifeboat])
    if egroup and has(con, "ENTRA_Membership"):   # members of one Entra group, now or who have lost it (kubernetes-config#234)
        where.append(f"a.key IN (SELECT key FROM ENTRA_Membership WHERE group_id = ? AND {'NOT ' if egroup_state == 'lost' else ''}held_now)")
        params.append(egroup.strip().lower())
    confirmed = "l.state = 'confirmed'" if has(con, "LIFEBOAT_Latest") else "FALSE"
    lb_join = "LEFT JOIN LIFEBOAT_Latest l ON l.item_id = i.item_id" if has(con, "LIFEBOAT_Latest") else ""
    names = "DASH_Names" if has(con, "DASH_Names") else "(SELECT NULL::VARCHAR AS key, NULL::VARCHAR AS name)"
    base = (f"""SELECT a.key, a.user, n.name, a.email, a.login, a.role, a.classification, a.unit, a.sub_unit, a.person, a.last_login,
                       ({period}) AS signin_period, a.joined, a.items, a.feature_gb, a.file_gb, a.groups_owned, a.projected,
                       a."group", a.supervisor, a.protected,
                       COALESCE(b.lb_items, 0) AS lb_items, COALESCE(b.lb_backed, 0) AS lb_backed,
                       COALESCE(b.lb_items, 0) - COALESCE(b.lb_backed, 0) AS lb_not_ready,
                       COALESCE(b.lb_backed_gb, 0) AS lb_backed_gb,
                       CASE WHEN b.lb_items > 0 THEN b.lb_backed / b.lb_items END AS lb_share
                FROM DASH_Account a
                LEFT JOIN {names} n ON n.key = a.key
                LEFT JOIN (SELECT i.key, COUNT(*) AS lb_items, COUNT(*) FILTER (WHERE {confirmed}) AS lb_backed,
                                  COALESCE(SUM(i.feature_gb) FILTER (WHERE {confirmed}), 0) AS lb_backed_gb
                           FROM DASH_Item i {lb_join} GROUP BY i.key) b ON b.key = a.key
                WHERE {' AND '.join(where)}""")
    total, found = _listing(con, base, params, ACCOUNT_SORTS, sort, desc, offset, csv_out, "key")
    for x in found:
        x["feature_gb"], x["file_gb"], x["lb_backed_gb"] = r(x["feature_gb"] or 0), r(x["file_gb"] or 0), r(x["lb_backed_gb"])
        x["lb_share"] = None if x["lb_share"] is None else round(float(x["lb_share"]), 3)
    out = {"edition": "full", "as_of": str(as_of), "total": total, "offset": int(offset or 0), "page": LIST_PAGE, "rows": found,
           "facets": {"lifeboat": list(ACCOUNT_LIFEBOAT), "role": _facet(con, "DASH_Account", "role"), "classification": _facet(con, "DASH_Account", "classification"),
                      "projected": _facet(con, "DASH_Account", "projected"), "login": _facet(con, "DASH_Account", "login"),
                      "signin": [l_ for _, l_ in LOGIN_PERIODS] + ["never logged in"]
                      + [str(y) for (y,) in con.execute("SELECT DISTINCT year(TRY_CAST(last_login AS DATE)) AS y FROM DASH_Account "
                                                        "WHERE y IS NOT NULL ORDER BY y DESC").fetchall()],
                      "owns": ["yes", "no"], "groups": ["yes", "no"]}}
    if not csv_out:
        out.update(lookups(con, [x["user"] for x in found] + [x["supervisor"] for x in found]))
    return out


def item_list(con, named, q="", item_type="", owner_status="", viewed="", share="", tier="", lifeboat="",
              sort="feature_gb", desc=True, offset=0, csv_out=False):
    """Every item (full edition only), filtered and sorted: title, owner or item id (q), type, its owner's Entra
    classification, last-viewed period, sharing, removal group and Lifeboat check (confirmed, failed, missing,
    not checked)."""
    if not named or not has(con, "DASH_Item"):
        return None
    as_of = latest_snapshot(con)[0]
    period = _period("i.last_viewed", as_of, VIEW_PERIODS, "never viewed")
    lb = has(con, "LIFEBOAT_Latest")
    lb_join = "LEFT JOIN LIFEBOAT_Latest l ON l.item_id = i.item_id" if lb else ""
    lb_state = "COALESCE(l.state, 'not checked')" if lb else "'not checked'"
    lb_sub = ("CASE WHEN l.owner_substituted THEN l.lifeboat_owner END"
              if lb and "owner_substituted" in {c_[0] for c_ in con.execute("DESCRIBE LIFEBOAT_Latest").fetchall()} else "NULL::VARCHAR")
    where, params = ["TRUE"], []
    if q:
        where.append("(lower(i.title) LIKE ? OR lower(i.owner) LIKE ? OR i.item_id = ?)")
        params += [f"%{q.lower()}%", f"%{q.lower()}%", q.strip().lower()]
    for col, v in (("i.item_type", item_type), ("a.classification", owner_status), ("i.share", share), ("i.tier", tier)):
        if v:
            where.append(f"{col} = ?")
            params.append(v)
    if viewed:
        where.append(f"({period}) = ?")
        params.append(viewed)
    if lifeboat == "owner substituted":
        where.append(f"{lb_sub} IS NOT NULL")
    elif lifeboat:
        where.append(f"{lb_state} = ?")
        params.append(lifeboat)
    base = (f"""SELECT i.item_id, i.title, i.item_type, i.owner, a.classification AS owner_status, i.created, i.modified, i.last_viewed,
                       ({period}) AS viewed_period, i.feature_gb, i.file_gb, i.share, i.tier, {lb_state} AS lifeboat,
                       {"CAST(l.checked_at AS DATE)" if lb else "NULL"} AS lifeboat_checked, {lb_sub} AS lifeboat_held_by
                FROM DASH_Item i LEFT JOIN DASH_Account a ON a.key = i.key {lb_join}
                WHERE {' AND '.join(where)}""")
    total, found = _listing(con, base, params, ITEM_SORTS, sort, desc, offset, csv_out, "item_id")
    for x in found:
        x["feature_gb"], x["file_gb"] = r(x["feature_gb"] or 0), r(x["file_gb"] or 0)
        for k in ("created", "modified", "last_viewed", "lifeboat_checked"):
            x[k] = "" if x[k] is None else str(x[k])
    out = {"edition": "full", "as_of": str(as_of), "total": total, "offset": int(offset or 0), "page": LIST_PAGE, "rows": found,
           "facets": {"item_type": _facet(con, "DASH_Item", "item_type"), "share": _facet(con, "DASH_Item", "share"),
                      "tier": _facet(con, "DASH_Item", "tier"), "owner_status": _facet(con, "DASH_Account", "classification"),
                      "viewed": [l_ for _, l_ in VIEW_PERIODS] + ["never viewed"],
                      "lifeboat": ["confirmed", "owner substituted", "failed", "missing", "not checked"]}}
    if not csv_out:
        out.update(lookups(con, [x["owner"] for x in found] + [x["item_id"] for x in found]))
    return out


GROUP_SORTS = {"members_now": "members_now", "current_group": "current_group", "name": "lower(COALESCE(name, group_id))", "current_now": "current_now",
               "not_current_now": "not_current_now", "lost": "lost", "last_lost": "last_lost", "first_seen": "first_seen",
               "not_current_share": "not_current_share"}


def entra_group_list(con, named, q="", current="", named_only="", sort="members_now", desc=True, offset=0, csv_out=False):
    """Every Entra group the members are in or have been in (full edition only; kubernetes-config#234): its name, whether
    it counts as a current affiliation, and its members now (current and not current) and lost, from ENTRA_Group."""
    if not named or not has(con, "ENTRA_Group"):
        return None
    where, params = ["TRUE"], []
    if q:
        where.append("(lower(COALESCE(name, '')) LIKE ? OR group_id LIKE ?)")
        params += [f"%{q.lower()}%"] * 2
    if current in ("yes", "no"):
        where.append("current_group" if current == "yes" else "NOT current_group")
    if named_only in ("yes", "no"):
        where.append("name IS NOT NULL" if named_only == "yes" else "name IS NULL")
    base = f"""SELECT *, CASE WHEN members_now > 0 THEN not_current_now / members_now END AS not_current_share
               FROM ENTRA_Group WHERE {' AND '.join(where)}"""
    total, found = _listing(con, base, params, GROUP_SORTS, sort, desc, offset, csv_out, "group_id")
    for x in found:
        x["first_seen"], x["last_lost"] = str(x["first_seen"] or ""), str(x["last_lost"] or "")
        x["not_current_share"] = None if x["not_current_share"] is None else round(float(x["not_current_share"]), 3)
    return {"edition": "full", "as_of": str(latest_snapshot(con)[0]), "total": total, "offset": int(offset or 0), "page": LIST_PAGE,
            "rows": found, "facets": {"current": ["yes", "no"], "named_only": ["yes", "no"]}}


REMOVED_SORTS = {"removed_by": "removed_by", "lifeboat_release_on": "lifeboat_release_on", "title": "lower(COALESCE(title, id))",
                 "owner": "lower(owner)", "kind": "kind", "item_type": "item_type", "reason_code": "reason_code",
                 "feature_gb": "feature_gb", "file_gb": "file_gb", "last_seen": "last_seen", "lifeboat_state": "lifeboat_state"}


def removed_list(con, named, q="", kind="", reason="", release="", held="", sort="removed_by", desc=True, offset=0, csv_out=False):
    """What has left ArcGIS Online and has a copy in the Lifeboat (tools/publish_serving_db.py, REMOVED_Record): when,
    why, and the date it may leave the Lifeboat (180 days later; Dan, 7 December 2026). release: "reached" or "not yet".
    held: "substituted" for copies held under another account in the Lifeboat."""
    if not named or not has(con, "REMOVED_Record"):
        return None
    where, params = ["TRUE"], []
    if q:
        where.append("(lower(COALESCE(title, '')) LIKE ? OR lower(owner) LIKE ? OR id = ?)")
        params += [f"%{q.lower()}%", f"%{q.lower()}%", q.strip().lower()]
    for col, v in (("kind", kind), ("reason_code", reason)):
        if v:
            where.append(f"{col} = ?")
            params.append(v)
    if release in ("reached", "not yet"):
        where.append("lifeboat_release_on <= current_date" if release == "reached" else "lifeboat_release_on > current_date")
    if held == "substituted":
        where.append("owner_substituted")
    base = f"SELECT * FROM REMOVED_Record WHERE {' AND '.join(where)}"
    total, found = _listing(con, base, params, REMOVED_SORTS, sort, desc, offset, csv_out, "kind, id")
    for x in found:
        x["feature_gb"], x["file_gb"] = r(x["feature_gb"] or 0), r(x["file_gb"] or 0)
        for k in ("last_seen", "removed_by", "lifeboat_release_on"):
            x[k] = "" if x[k] is None else str(x[k])[:10]
    out = {"edition": "full", "as_of": str(latest_snapshot(con)[0]), "total": total, "offset": int(offset or 0), "page": LIST_PAGE,
           "rows": found, "facets": {"type": ["item", "account"], "reason": _facet(con, "REMOVED_Record", "reason_code"),
                                     "release": ["reached", "not yet"], "held": ["substituted"]}}
    if not csv_out:
        out.update(lookups(con, [x["owner"] for x in found] + [x["id"] for x in found]))
    return out


def columns_of(con, table):
    return {c for (c,) in con.execute("SELECT column_name FROM duckdb_columns() WHERE table_name = ?", [table]).fetchall()}


def removals_done(con, named):
    """The deletion ledger (full edition only; kubernetes-config#230): every recorded set with its reason and approval,
    and each run of it (dry or live) with what was done, or would be, to each item or account."""
    if not named:
        return None
    if not has(con, "DELETE_Set"):
        return {"edition": "full", "sets": [], "actions": {}}
    sets = rows(con, """SELECT s.*, (SELECT MAX(acted_at) FROM DELETE_Action a WHERE a.set_id = s.set_id AND a.phase = 'live') AS live_at
                        FROM DELETE_Set s ORDER BY created_at DESC""")
    acts = rows(con, "SELECT *, acted_at AS at FROM DELETE_Action ORDER BY acted_at DESC, target_id") if has(con, "DELETE_Action") else []
    by_set = {}
    for a in acts:
        a.pop("acted_at", None); a["feature_gb"], a["file_gb"], a["at"] = r(a["feature_gb"]), r(a["file_gb"]), str(a["at"])[:16]
        by_set.setdefault(a["set_id"], []).append(a)
    for s_ in sets:
        s_["created_at"], s_["live_at"] = str(s_["created_at"])[:16], str(s_["live_at"] or "")[:16]
        runs = {}
        for a in by_set.get(s_["set_id"], []):
            v = runs.setdefault(a["run_id"], {"run_id": a["run_id"], "phase": a["phase"], "at": a["at"], "delete": 0, "skip": 0, "feature_gb": 0.0})
            if a["result"] in ("deleted", "done", "made private", "disabled", "shared again", "enabled")                     or (a["action"] or "").startswith("would ") and a["action"] != "would skip":
                v["delete"] += 1; v["feature_gb"] = r(v["feature_gb"] + a["feature_gb"])
            else:
                v["skip"] += 1
        s_["runs"] = sorted(runs.values(), key=lambda v: v["at"], reverse=True)
    # each restored copy (delete_restore.py), so a set shows where every item went back (Dan, 7 December 2026: "if it
    # was restored or not")
    restores = {}
    if has(con, "DELETE_Restore"):
        for x in rows(con, """SELECT set_id, item_id, restored_id, restored_url, owner, restored_at, passed, failed_tests
                              FROM DELETE_Restore ORDER BY restored_at"""):
            x["restored_at"] = str(x["restored_at"] or "")[:16]
            restores.setdefault(x["set_id"], {}).setdefault(x["item_id"], []).append(x)
    return {"edition": "full", "sets": sets, "actions": by_set, "restores": restores,
            **lookups(con, [a["owner"] for a in acts] + [a["target_id"] for a in acts])}


def evidence(con, named, kind, key):
    """The audit trail (full edition only; kubernetes-config#236): the evidence of the newest Lifeboat check of an item,
    the newest verification of an account or a group, or every piece of evidence frozen with a deletion set's runs.
    Each with the SHA-256 it was sealed with when it was recorded."""
    if not named:
        return None
    key = (key or "").strip()
    one = lambda sql, p: (lambda r_: r_[0] if r_ else None)(rows(con, sql, p))
    if kind == "item" and has(con, "LIFEBOAT_Evidence"):
        found = one("SELECT * FROM LIFEBOAT_Evidence WHERE item_id = ?", [key])
    elif kind == "account" and has(con, "LIFEBOAT_AccountCheck"):
        found = one("SELECT * FROM LIFEBOAT_AccountCheck WHERE lower(account) = ? ORDER BY verified_at DESC LIMIT 1", [key.lower()])
    elif kind == "group" and has(con, "LIFEBOAT_GroupCheck"):
        found = one("SELECT * FROM LIFEBOAT_GroupCheck WHERE group_id = ? ORDER BY verified_at DESC LIMIT 1", [key.lower()])
    elif kind == "set" and has(con, "DELETE_Evidence"):
        found = rows(con, "SELECT * FROM DELETE_Evidence WHERE set_id = ? ORDER BY run_id, target_kind, target_id", [key]) or None
        return None if found is None else {"edition": "full", "set_id": key, "rows": [{k: (str(v) if v is not None and k in ("frozen_at", "checked_at") else v)
                                                                                        for k, v in x.items()} for x in found]}
    else:
        return None
    if not found:
        return None
    out = {k: (str(v) if isinstance(v, (datetime.date, datetime.datetime)) else v) for k, v in found.items() if k != "evidence"}
    out["evidence"] = json.loads(found["evidence"]) if found.get("evidence") else None
    return {"edition": "full", "kind": kind, **out}


def sweep(con, named):
    """The Lifeboat sweep's progress and results (Dan, 7 December 2026: "keep track of the sweep results in the site so
    I can always know what the status is"), as of the newest run handed over: where it is in its owner order, each
    item's latest check by year and by month, what fails, and its recent runs."""
    if not named:
        return None
    if not has(con, "LIFEBOAT_Check"):
        return {"edition": "full", "years": [], "months": [], "failures": [], "runs": [], "queue": None}
    L = "(SELECT * FROM LIFEBOAT_Check QUALIFY ROW_NUMBER() OVER (PARTITION BY item_id ORDER BY checked_at DESC) = 1)"
    restored = {y for (y,) in con.execute("SELECT DISTINCT year FROM LIFEBOAT_RestoredYears").fetchall()} if has(con, "LIFEBOAT_RestoredYears") else set()
    years = rows(con, f"""SELECT backup_year AS year, COUNT(*) AS checked, COUNT(*) FILTER (WHERE passed) AS passed,
        COUNT(*) FILTER (WHERE found = false) AS missing, COUNT(*) FILTER (WHERE found AND NOT passed) AS failed,
        COUNT(DISTINCT lower(item_owner)) AS owners FROM {L} WHERE backup_year IS NOT NULL GROUP BY 1 ORDER BY 1""")
    for y in years:
        y["restored"] = y["year"] in restored
    months = rows(con, f"""SELECT backup_year AS year, month(TRY_CAST(created AS TIMESTAMP)) AS month, COUNT(*) AS checked,
        COUNT(*) FILTER (WHERE found = false) AS missing FROM {L}
        WHERE backup_year IN (SELECT backup_year FROM {L} GROUP BY 1 HAVING COUNT(*) FILTER (WHERE found = false) > 0)
        GROUP BY 1, 2 ORDER BY 1, 2""")
    failures = rows(con, f"""SELECT trim(t) AS test, COUNT(*) AS items FROM (SELECT unnest(string_split(failed_tests, ',')) AS t FROM {L}
        WHERE found AND NOT passed AND COALESCE(failed_tests, '') <> '') GROUP BY 1 ORDER BY 2 DESC""")
    run_cols = columns_of(con, "LIFEBOAT_Runs") if has(con, "LIFEBOAT_Runs") else set()
    runs, queue = [], None
    if run_cols:
        b = "batch" if "batch" in run_cols else "NULL::VARCHAR AS batch"
        qs = "queue_size" if "queue_size" in run_cols else "NULL::INTEGER AS queue_size"
        ck = "checked" if "checked" in run_cols else "NULL AS checked"
        cf = "carried_forward" if "carried_forward" in run_cols else "NULL AS carried_forward"
        runs = rows(con, f'SELECT run_id, "at", {b}, {qs}, items, passed, {ck}, {cf}, seconds FROM LIFEBOAT_Runs ORDER BY "at" DESC LIMIT 60')
        for r_ in runs:
            r_["at"] = str(r_["at"])[:16]
        last = next((r_ for r_ in runs if (r_["batch"] or "").startswith("owners-") and r_["queue_size"]), None)
        if last:
            done = int(last["batch"].split("-")[2])
            queue = {"done": done, "size": last["queue_size"], "batch": last["batch"], "at": last["at"]}
    totals = rows(con, f"""SELECT COUNT(*) AS checked, COUNT(*) FILTER (WHERE passed) AS passed, COUNT(*) FILTER (WHERE found = false) AS missing,
        COUNT(*) FILTER (WHERE found AND NOT passed) AS failed, COUNT(DISTINCT lower(item_owner)) AS owners, MAX(checked_at) AS newest FROM {L}""")[0]
    totals["newest"] = str(totals["newest"] or "")[:16]
    since = rows(con, f"""SELECT COUNT(*) AS n FROM LIFEBOAT_Check WHERE checked_at >= (SELECT MAX(checked_at) FROM LIFEBOAT_Check) - INTERVAL 24 HOUR""")[0]["n"]
    return {"edition": "full", "totals": totals, "last_24h": since, "queue": queue, "years": years, "months": months,
            "failures": failures, "runs": runs}


def dependencies(con, named):
    """The org-wide item dependencies' progress (tools/item_dependencies.py; Dan, 8 December 2026: "view the progress of
    the dependency map", renamed 6A/7A): how much of each item type is read, the links found by kind, the runs, and the latest errors."""
    if not named:
        return None
    import sys as _s, os as _o
    _s.path.insert(0, _o.path.join(_o.path.dirname(_o.path.dirname(_o.path.abspath(__file__))), "tools"))
    from dependency_types import DEFINITION_TYPES, RELATED_TYPES
    types = sorted(DEFINITION_TYPES | RELATED_TYPES)
    have_item = has(con, "DASH_Item")
    kind_of = lambda t: "map or app (definition read)" if t in DEFINITION_TYPES else "service (registered links)"
    if not has(con, "AGOL_ItemDepsRead"):
        totals = rows(con, "SELECT item_type, COUNT(*) AS items FROM DASH_Item WHERE item_type IN (SELECT UNNEST(?)) GROUP BY 1",
                      [types]) if have_item else []
        # before the first run: every column present (a missing one showed NaN and an empty "What is read", 8 Dec 2026)
        return {"edition": "full", "by_type": [{**t, "mapped": 0, "errors": 0, "links": 0, "skipped": 0, "kind": kind_of(t["item_type"])}
                                               for t in totals], "via": [], "runs": [], "errors": [], "started": False}
    by_type = rows(con, """WITH e AS (SELECT item_type, COUNT(*) AS items FROM DASH_Item WHERE item_type IN (SELECT UNNEST(?)) GROUP BY 1),
        r AS (SELECT item_type, COUNT(*) FILTER (WHERE status NOT LIKE 'error%') AS mapped, COUNT(*) FILTER (WHERE status LIKE 'error%') AS errors,
                     SUM(links) AS links, COUNT(*) FILTER (WHERE status LIKE 'skipped%') AS skipped FROM AGOL_ItemDepsRead GROUP BY 1)
        SELECT e.item_type, e.items, COALESCE(r.mapped, 0) AS mapped, COALESCE(r.errors, 0) AS errors, COALESCE(r.skipped, 0) AS skipped,
               COALESCE(r.links, 0) AS links FROM e LEFT JOIN r USING (item_type) ORDER BY e.items DESC""", [types]) if have_item else []
    for t in by_type:
        t["kind"] = kind_of(t["item_type"])
    via = rows(con, "SELECT via, COUNT(*) AS links, COUNT(DISTINCT item_id) AS items FROM AGOL_ItemDeps GROUP BY 1 ORDER BY 2 DESC")         if has(con, "AGOL_ItemDeps") else []
    runs = rows(con, "SELECT * FROM AGOL_ItemDepsRuns ORDER BY started DESC LIMIT 30") if has(con, "AGOL_ItemDepsRuns") else []
    for r_ in runs:
        # how long it ran and how fast, for the write-up (Dan, 8 December 2026: "keep track of how long everything takes")
        end = r_.get("finished") or r_.get("last_word")
        mins = (end - r_["started"]).total_seconds() / 60 if end and r_.get("started") else None
        r_["minutes"] = round(mins, 1) if mins is not None else None
        r_["per_minute"] = round(r_["read"] / mins) if mins and r_.get("read") else None
        r_["status"] = r_.get("status") or ("finished" if r_.get("finished") else "")
        r_["started"], r_["finished"] = str(r_["started"])[:16], str(r_["finished"] or "")[:16]
        for k in ("last_word",):
            r_[k] = str(r_.get(k) or "")[:16]
    errors = rows(con, """SELECT r.item_id, r.item_type, r.status, CAST(r.read_at AS VARCHAR) AS read_at, i.title, i.owner
        FROM AGOL_ItemDepsRead r LEFT JOIN DASH_Item i USING (item_id) WHERE r.status LIKE 'error%' ORDER BY r.read_at DESC LIMIT 200""")         if have_item else []
    return {"edition": "full", "by_type": by_type, "via": via, "runs": runs, "errors": errors, "started": True}


VIEWS = {"dependencies": dependencies, "sweep": sweep, "removals_done": removals_done, "students": students, "base": base, "overview": overview, "history": history, "people": people, "review": review, "backup": backup}
def sweep_items(con, named, key):
    """The items and owners behind one part of the sweep page (Dan, 7 December 2026: "drill down into the backup and
    sweep results to see which users and which items have failed", and export them "so they can be re-run with the
    backup tool again"). key: <what>:<state>, what = all, a year (2018), a month (2018-02) or test-<name>; state =
    missing (not in the Lifeboat), failed (found, a test failed), problems (both) or passed."""
    if not named or not has(con, "LIFEBOAT_Check"):
        return None
    what, _, state = (key or "").partition(":")
    cond = {"missing": "found = false", "failed": "found AND NOT passed", "problems": "NOT passed", "passed": "passed"}.get(state)
    if cond is None:
        return None
    params = []
    if what.startswith("test-"):
        cond += " AND list_contains(list_transform(string_split(COALESCE(failed_tests, ''), ','), x -> trim(x)), ?)"
        params.append(what[5:])
    elif len(what) == 7 and what[4] == "-" and what[:4].isdigit() and what[5:].isdigit():
        cond += " AND backup_year = ? AND month(TRY_CAST(created AS TIMESTAMP)) = ?"
        params += [int(what[:4]), int(what[5:])]
    elif what.isdigit():
        cond += " AND backup_year = ?"
        params.append(int(what))
    elif what != "all":
        return None
    L = f"(SELECT * FROM LIFEBOAT_Check QUALIFY ROW_NUMBER() OVER (PARTITION BY item_id ORDER BY checked_at DESC) = 1) WHERE {cond}"
    items = rows(con, f"""SELECT item_id, title, item_type, item_owner AS owner, CAST(created AS DATE) AS created, backup_year,
        CASE WHEN passed THEN 'passed' WHEN found = false THEN 'missing' ELSE 'failed' END AS state, failed_tests,
        CAST(checked_at AS VARCHAR) AS checked_at, run_id, agol_url, lifeboat_url FROM {L} ORDER BY lower(item_owner), created, item_id""", params)
    # each owner's last sign-in (Dan, 7 December 2026: "include the last login of the user on all of the sweeps pages")
    login = {}
    if has(con, "DASH_Account"):
        names = sorted({(x["owner"] or "").lower() for x in items})
        if names:
            login = {u: str(l or "")[:10] for u, l in con.execute(
                "SELECT lower(user), last_login FROM DASH_Account WHERE lower(user) IN (SELECT unnest(?))", [names]).fetchall()}
    for x in items:
        x["created"], x["checked_at"] = str(x["created"] or ""), (x["checked_at"] or "")[:16]
        x["owner_last_login"] = login.get((x["owner"] or "").lower(), "")
    # each item's size from the newest item report (Dan, 7 December 2026: "sizes next to each owner's various types of
    # items so I can sort by those columns"); an item gone from the report has no size
    size = {}
    if has(con, "DASH_Item") and items:
        size = {i: (f or 0.0, g or 0.0) for i, f, g in con.execute(
            "SELECT item_id, feature_gb, file_gb FROM DASH_Item WHERE item_id IN (SELECT unnest(?))", [[x["item_id"] for x in items]]).fetchall()}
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
            **lookups(con, [x["owner"] for x in items])}


KEYED_VIEWS = {"account": account, "group": group, "scope": scope, "sweep_items": sweep_items}   # /api/v1/<view>/<key>
