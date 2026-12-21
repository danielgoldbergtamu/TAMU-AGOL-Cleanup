"""The live delete step (kubernetes-config#237): runs one recorded, approved set of the deletion ledger against
ArcGIS Online.

**Only on the maintainer's written go-ahead in chat for this set and this run** (CLAUDE.md, "Deleting", hard rule).
Nothing in this file is called by the pipeline, the cluster or the site; it runs only from `delete_ledger.py live`,
typed by hand on the maintainer's workstation, signed in with his ArcGIS Pro sign-in (agol_db.agol_gis(personal=True)).

It refuses unless:
  - the set is recorded (delete_ledger.py new-set), the file given is that file (same SHA-256), and today's dry run of it
    exists;
  - --confirm repeats the set id;
  - every owner in the set is looked up again in Entra by this run itself (recheck_owners: the maintainer's Microsoft
    sign-in, only the set's owners, seconds), and each result is stored in the ledger (DELETE_EntraRecheck) with its
    time. That replaces waiting for a full lookup and a daily run on a delete day (kubernetes-config#345; D-0206, 21
    December 2026: "1a - but we need to store the results of the lookup so that they are marked as fresh"). The run's
    decisions read the recheck, not the site's older lookup (rule 6: snapshots go stale).

Then, in order:
  1  the Lifeboat is checked again for every owner in the set (tools/lifeboat_check.py --owners --recheck, every year),
     and only this run's results count;
  2  each account takes one of two paths (CLAUDE.md, "Deleting", rule 2; decided 7 December 2026, 1A 2A 3A 4A):
       unreachable  not in Entra, no supervisor ever recorded, only TAMU addresses, no sign-in for LONG_GONE_YEARS
                    (never signed in: created that long ago), and nobody current depending on its content: deleted in
                    this run, with no week and no 30-day notice. Each item still needs its own confirmed Lifeboat copy;
                    items whose copy is not confirmed stay until they pass, and so does any item one of them uses
                    (D-0196, 14 December 2026: per item, no longer the whole account's check);
       normal       the 30-day notice must be over (status "listed for removal"); the items are made private (their
                    groups kept) and recorded, and a run at least DEPRECATE_DAYS later deletes those still private;
  3  each item is read again from ArcGIS Online: gone, owner changed, delete protection, or a failed recheck skip it;
     items go to the organization's recycle bin unless --permanent;
  4  accounts (account sets): deleted only once they own no items and the Lifeboat account check is complete, after
     the groups they own are deleted, and only if each of those groups is in the Lifeboat. Content is never reassigned.

Every target gets a DELETE_Action row (phase deprecate or live: what was done, the result, the path and the evidence
it relied on) and a line in reports/runs/<run id>/results.csv. The protected list is read again before each
change. At most --cap changes per run.
"""
import copy
import csv
import datetime
import json
import os
import re
import sys

import duckdb

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import agol_db as db  # noqa: E402
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ledger_pg  # noqa: E402

LONG_GONE_YEARS = 3      # 1A "for now": dropped once the old data is cleaned out
DEPRECATE_DAYS = 7       # rule 2: a week for dependants to reply
DEFAULT_CAP = 200        # changes (made private, deleted) per run
TAMU_DOMAINS = ("tamu.edu", "tamus.edu")
NOT_IN_ENTRA = "not in Entra"
NOTICE_OVER = "listed for removal"   # DeleteStatus 2, as the site names it


def norm(v):
    return str(v or "").strip().lower()


def tamu_address(a):
    d = norm(a).rsplit("@", 1)[-1]
    return any(d == t or d.endswith("." + t) for t in TAMU_DOMAINS)


def addresses(*values):
    return sorted({norm(v) for v in values if "@" in str(v or "")})


_FACTS = {}


def facts_for(serve):
    """Facts(serve), read once per process and source (a dry run asks for them twice); a file again once it changed."""
    key = (serve, os.path.getmtime(serve), os.path.getsize(serve)) if serve != POSTGRES and os.path.exists(serve) else (serve,)
    if key not in _FACTS:
        _FACTS[key] = Facts(serve)
    return _FACTS[key]


POSTGRES = "postgres"   # --serve's default since phase 5 (D-0182, 2A): the facts from the cluster's Postgres


class Facts:
    """What the site's database knows about accounts and items: from the cluster's Postgres (serve_path "postgres",
    read-only, through tools/ledger_pg.py; D-0182, 2A), or from a DuckDB file holding the same tables (a path; the tests). The
    SQL runs on both: names in lower case, DISTINCT ON, no parameters."""

    def __init__(self, serve_path):
        if serve_path == POSTGRES:
            import ledger_pg
            con = ledger_pg.connect_read()
            tabs = {t: t for (t,) in con.execute("SELECT DISTINCT table_name FROM information_schema.tables "
                                                  "WHERE table_schema IN ('site', 'public')").fetchall()}
        else:
            con = duckdb.connect(serve_path, read_only=True)
            tabs = {t.lower(): t for (t,) in con.execute("SELECT table_name FROM information_schema.tables").fetchall()}
        try:
            self._read(con, tabs)
        finally:
            con.close()

    def _read(self, con, tabs):
        self.accounts = {}
        for row in con.execute('SELECT key, "user", email, classification, status, supervisor, protected, last_login, joined '
                               "FROM dash_account").fetchall():
            k = dict(zip(["key", "user", "email", "classification", "status", "supervisor", "protected", "last_login", "joined"], row))
            self.accounts[norm(k["user"] or k["key"])] = k
        # held owners: only "Affiliation - affiliate" or "- member" in Entra (the maintainer, 7 December 2026)
        self.held = db.held_accounts(con)
        self.supervised = set()   # addresses with a supervisor ever recorded (HIST_Supervisors keeps every sighting)
        if "hist_supervisors" in tabs:
            self.supervised = {norm(u) for (u,) in con.execute(
                "SELECT DISTINCT useremail FROM hist_supervisors WHERE COALESCE(TRIM(manageremail), '') <> ''").fetchall()}
        self.used_by, self.item_owner, self.item_groups = {}, {}, {}
        if "lifeboat_check" in tabs:
            for iid, owner, detail, gids in con.execute(
                    "SELECT DISTINCT ON (item_id) item_id, item_owner, detail, group_ids FROM lifeboat_check "   # "owner" there is a test, not a name
                    "ORDER BY item_id, checked_at DESC").fetchall():
                self.item_owner[iid] = owner
                self.item_groups[iid] = json.loads(gids) if gids else []
                for d in (json.loads(detail or "{}").get("depends_on") or []):
                    self.used_by.setdefault(d, []).append(iid)
        # the org-wide item dependencies (tools/item_dependencies.py, kubernetes-config#279): every item, not only those the
        # sweep reached with a Lifeboat copy, and links by service address and registered relationships too
        if "agol_itemdeps" in tabs:
            for iid, d in con.execute("SELECT DISTINCT item_id, depends_on FROM agol_itemdeps ORDER BY 1, 2").fetchall():
                if iid not in self.used_by.setdefault(d, []):
                    self.used_by[d].append(iid)
        if "dash_item" in tabs:   # each item's owner now, for the items the sweep has not checked
            for iid, owner in con.execute("SELECT item_id, owner FROM dash_item").fetchall():
                self.item_owner.setdefault(iid, owner)
        self.group_members = {}
        if "agol_group" in tabs:
            for gid, members in con.execute("SELECT DISTINCT ON (group_id) group_id, members FROM agol_group "
                                            "ORDER BY group_id, read_at DESC").fetchall():
                self.group_members[gid] = json.loads(members or "null") or []
        # The newest item report: which items each account has shared with the organization or the public. A make-private
        # or disable set reads only these from ArcGIS Online, not every item (kubernetes-config#239, scale-up); None
        # when the copy has no item report, and then every item is read.
        self.shared_items, self.item_report = None, None
        reports = sorted(t for t in tabs if re.fullmatch(r"organizationitems_\d{4}_\d{2}_\d{2}", t))
        if reports:
            self.item_report = tabs[reports[-1]]
            self.shared_items = {}
            for owner, iid in con.execute(f'''SELECT "owner", "item id" FROM "{self.item_report}"
                                             WHERE "share level" IN ('org', 'public') AND COALESCE("in recycle bin", 'No') <> 'Yes'
                                             ORDER BY "owner", "item id"''').fetchall():
                self.shared_items.setdefault(norm(owner), []).append(iid)
        # for the recheck of a set's owners (recheck_owners): what the site classifies by (agol_db.current_groups: the
        # reviewed list, else Whitelisted_EntraID_Groups, and every group named as current), read here so it works on
        # Postgres as on DuckDB; the accounts tied to a person; the groups' recorded names
        self.group_names = {}
        for table, gid, name in (("hist_entragroupnames", "groupid", "name"), ("entra_group", "group_id", "name")):
            if table in tabs:
                for i, n in con.execute(f"SELECT {gid}, {name} FROM {tabs[table]}").fetchall():
                    if i and n:
                        self.group_names[str(i).strip().lower()] = str(n).strip()
        self.current_ids = {i for _, i in db.reviewed_current_groups()}
        if not self.current_ids and "whitelisted_entraid_groups" in tabs:
            self.current_ids = {str(i).strip().lower() for (i,) in con.execute(f'SELECT id FROM {tabs["whitelisted_entraid_groups"]}').fetchall() if i}
        self.current_ids |= {i for i, n in self.group_names.items() if db.current_by_name(n)}
        self.tied = {link["account"] for link in db.account_owner_links()}
        if "hist_accountnetids" in tabs:
            self.tied |= {norm(u) for (u,) in con.execute(f"SELECT username FROM {tabs['hist_accountnetids']}").fetchall()}
        self.rechecked = {}   # owner (lower) -> the time this run looked it up again in Entra (with_recheck)
        self.lookup_day = None   # the site's newest full lookup, for messages only: a run's decisions use its own recheck
        if "_meta" in tabs:
            stamps = [v.rsplit(" at ", 1)[-1] for (v,) in con.execute("SELECT value FROM _meta WHERE key LIKE 'entra_ingested:%'").fetchall()]
            days = [datetime.date.fromisoformat(s[:10]) for s in stamps if len(s) >= 10]
            self.lookup_day = max(days) if days else None

    def account(self, user):
        return self.accounts.get(norm(user), {})

    def current(self, user):
        return self.account(user).get("classification") == "current"

    def hold(self, user):
        """Why the owner is held (affiliate or member only in Entra; not identified), or None."""
        if self.current(user):
            return None
        if self.account(user).get("classification") == db.NOT_IDENTIFIED:
            return "not identified: only an address outside TAMU could be searched in Entra (tie the account to its owner)"
        return self.held.get(norm(user))

    def with_recheck(self, results):
        """A copy of these facts in which each rechecked owner's classification, supervisor and hold are this run's
        (results: recheck rows, as recheck_owners makes them). The site's facts are left as they were."""
        f = copy.copy(self)
        f.accounts, f.held, f.rechecked = dict(self.accounts), dict(self.held), dict(self.rechecked)
        for r in results:
            k = norm(r["owner"])
            a = dict(f.accounts.get(k) or {"key": r["owner"], "user": r["owner"], "email": r.get("email") or ""})
            a["classification"] = r["classification"]
            if r.get("supervisor_email"):   # a supervisor in Entra now: not unreachable (HIST_Supervisors keeps the old ones)
                a["supervisor"] = r["supervisor_email"]
            f.accounts[k] = a
            if r.get("hold_reason"):
                f.held[k] = r["hold_reason"]
            else:
                f.held.pop(k, None)
            f.rechecked[k] = r["checked_at"]
        return f


RECHECK_COLUMNS = ["checked_at", "set_id", "run_id", "phase", "owner", "email", "emails_tried", "found", "classification",
                   "site_classification", "hold_reason", "supervisor_email", "user_department", "working_email", "group_ids",
                   "group_names"]
RECHECK_SCHEMA = ("""CREATE TABLE IF NOT EXISTS DELETE_EntraRecheck (
    checked_at TIMESTAMP, set_id VARCHAR, run_id VARCHAR, phase VARCHAR, owner VARCHAR, email VARCHAR, emails_tried VARCHAR,
    found BOOLEAN, classification VARCHAR, site_classification VARCHAR, hold_reason VARCHAR, supervisor_email VARCHAR,
    user_department VARCHAR, working_email VARCHAR, group_ids VARCHAR, group_names VARCHAR)""")


def entra_lookup(members):
    """The real lookup: TAMU_AGOL_EntraID.recheck (the maintainer's Microsoft sign-in; a saved one is reused)."""
    import TAMU_AGOL_EntraID
    return TAMU_AGOL_EntraID.recheck(members)


ENTRA_LOOKUP = entra_lookup   # the tests put a fake here: nothing in them signs in


def recheck_owners(owners, facts, ledger_db, set_id, run_id, phase, now, lookup=None, con=None):
    """Looks up these owners again in Entra, now, and stores each result in DELETE_EntraRecheck (append-only, copied to
    Postgres with the rest of the ledger). Returns (the facts with the recheck applied, the rows). Refuses the run when
    the lookup cannot be made (no sign-in, no network) or leaves an owner unchecked (throttled): a set is never run on
    the site's older lookup (kubernetes-config#345, D-0206)."""
    owners = sorted({norm(o) for o in owners if norm(o)})
    if not owners:
        return facts, []
    members = [{"Username": facts.account(o).get("user") or o, "Email": facts.account(o).get("email") or "", "Name": ""} for o in owners]
    print(f"Entra: looking up again the {len(owners)} owner{'s' if len(owners) != 1 else ''} of the set (sign in if asked)...", flush=True)
    try:
        found = (lookup or ENTRA_LOOKUP)(members)
    except Exception as e:
        refuse(f"the Entra recheck of the set's owners could not be made ({type(e).__name__}: {str(e)[:200]}).")
    by_user = {norm(r.get("Username")): r for r in found.get("rows", [])}
    throttled = {norm(u) for u in list(found.get("errors", [])) + list(found.get("unread", []))}
    missing = [o for o in owners if o not in by_user or o in throttled]
    if missing:
        refuse(f"the Entra recheck did not complete for {len(missing)} owner(s): {', '.join(missing[:10])}.")
    names = {**facts.group_names, **{str(k).lower(): v for k, v in (found.get("group_names") or {}).items()}}
    import entra_hold
    out = []
    for o in owners:
        r = by_user[o]
        gids = [g.strip().lower() for g in (r.get("Groups") or "").split(",") if g.strip()]
        current_ids = set(facts.current_ids) | {g for g in gids if db.current_by_name(names.get(g))}
        cls = db.classify(r.get("EntraID_Status"), r.get("Groups"), r.get("EmailsTried"), current_ids, o in facts.tied)
        hold = None
        if cls != "current":
            hold = entra_hold.hold_reason([names[g] for g in gids if g in names])
        out.append({"checked_at": now, "set_id": set_id, "run_id": run_id, "phase": phase, "owner": o, "email": members[owners.index(o)]["Email"],
                    "emails_tried": r.get("EmailsTried") or "", "found": str(r.get("EntraID_Status")).strip() in ("1", "True"),
                    "classification": cls, "site_classification": facts.account(o).get("classification") or "not in the site",
                    "hold_reason": hold, "supervisor_email": r.get("ManagerEmail") or "", "user_department": r.get("UserDepartment") or "",
                    "working_email": r.get("WorkingEmail") or "", "group_ids": ",".join(gids),
                    "group_names": json.dumps({g: names[g] for g in gids if g in names}, sort_keys=True)})
    def store(c):
        c.execute(RECHECK_SCHEMA)
        c.executemany(f"INSERT INTO DELETE_EntraRecheck ({', '.join(RECHECK_COLUMNS)}) VALUES ({', '.join('?' * len(RECHECK_COLUMNS))})",
                      [[o_[col] for col in RECHECK_COLUMNS] for o_ in out])
    if con is not None:   # the caller's open ledger connection (a dry run)
        store(con)
    else:
        from delete_ledger import connect
        with connect(ledger_db) as c:
            store(c)
    for o_ in out:
        changed = "" if o_["classification"] == o_["site_classification"] else f" (the site had: {o_['site_classification']})"
        print(f"  {o_['owner']}: {o_['classification']}{changed}" + (f"; {o_['hold_reason']}" if o_["hold_reason"] else "")
              + (f"; supervisor {o_['supervisor_email']}" if o_["supervisor_email"] else ""), flush=True)
    return facts.with_recheck(out), out


def entra_note(facts, owner):
    """What each DELETE_Action row says of the Entra recheck its owner's decision used (DELETE_EntraRecheck holds the rest)."""
    at = facts.rechecked.get(norm(owner))
    return f"; Entra rechecked {at:%Y-%m-%d %H:%M}: {facts.account(owner).get('classification')}" if at else ""


def set_owners(kind, rows):
    return [(r.get("owner") if kind == "items" else r.get("user") or r.get("key") or "") for r in rows]


def as_date(v):
    if v in (None, "", -1):
        return None
    if isinstance(v, (int, float)):
        return datetime.datetime.fromtimestamp(v / 1000, datetime.timezone.utc).date() if v > 0 else None
    if isinstance(v, datetime.datetime):
        return v.date()
    if isinstance(v, datetime.date):
        return v
    try:
        return datetime.date.fromisoformat(str(v)[:10])
    except ValueError:
        return None


def unreachable(user, facts, today, live=None):
    """(True, []) when the account may skip the week and the notice; else (False, the conditions that fail).
    live: the account as read from ArcGIS Online now ({"email", "idp", "last_login", "created"}), else the site's copy.
    The Lifeboat is not a condition here: each item needs its own confirmed copy, and the account itself is removed only
    once its account check is complete (D-0196, 14 December 2026)."""
    a, live = facts.account(user), live or {}
    why = []
    if a.get("classification") != NOT_IN_ENTRA:
        why.append(f"in Entra ({a.get('classification') or 'not in the site'})")
    addrs = addresses(live.get("email"), live.get("idp"), a.get("email"))
    if (a.get("supervisor") or "").strip() or any(x in facts.supervised for x in addrs):
        why.append("a supervisor is on record")
    if not addrs:
        why.append("no address on the account")
    elif any(not tamu_address(x) for x in addrs):
        why.append("an address outside TAMU")
    last = as_date(live.get("last_login")) if live else as_date(a.get("last_login"))
    since = last or (as_date(live.get("created")) if live else as_date(a.get("joined")))
    try:
        floor = today.replace(year=today.year - LONG_GONE_YEARS)
    except ValueError:   # 29 February
        floor = today.replace(year=today.year - LONG_GONE_YEARS, day=28)
    if since is None or since > floor:
        why.append(f"signed in or created within {LONG_GONE_YEARS} years" if since else "no sign-in or creation date")
    return not why, why


def current_dependents(item_ids, groups_of, facts, deleting=()):
    """Reasons someone current depends on these items: a current owner's item uses one, or a group one is shared to
    has a current member (decision 2A). groups_of: {item id: [group ids]} as read now."""
    out, deleting = [], set(deleting)
    for iid in item_ids:
        for u in facts.used_by.get(iid, []):
            if u not in deleting and facts.current(facts.item_owner.get(u)):
                out.append(f"{iid} is used by {u}, owned by a current member")
        for gid in groups_of.get(iid, []):
            n = sum(1 for m in facts.group_members.get(gid, []) if facts.current(m))
            if n:
                out.append(f"{iid} is shared to group {gid}, with {n} current member{'s' if n != 1 else ''}")
    return out


class ArcGIS:
    """The few ArcGIS Online calls the delete step makes, as plain values. Signed in as the maintainer
    (GIS("home")); the tests use a fake with the same methods."""

    def __init__(self, gis):
        self.gis = gis

    def item(self, iid):
        it = self.gis.content.get(iid)
        if it is None:
            return None
        try:
            groups = [g.id for g in it.sharing.groups.list()]
        except Exception:
            groups = [g.id for g in (it.shared_with or {}).get("groups", [])]
        return {"id": it.id, "owner": it.owner, "title": it.title, "type": it.type, "access": it.access,
                "protected": bool(it.protected), "modified": it.modified, "groups": groups, "_obj": it}

    def make_private(self, item):
        """Off the organization and the public; its groups are kept (rule 2: its hooks in maps and groups stay)."""
        from arcgis.gis import SharingLevel
        item["_obj"].sharing.sharing_level = SharingLevel.PRIVATE

    def set_access(self, item, access):
        """Shares the item again with the organization or the public (undo); its groups are untouched."""
        from arcgis.gis import SharingLevel
        item["_obj"].sharing.sharing_level = {"org": SharingLevel.ORG, "public": SharingLevel.EVERYONE}[access]

    def disable_user(self, user):
        return bool(user["_obj"].disable())

    def enable_user(self, user):
        return bool(user["_obj"].enable())

    def can_delete(self, item):
        r = item["_obj"].delete(dry_run=True)
        return (bool(r.get("can_delete")), json.dumps({k: v for k, v in r.items() if k != "details"}, default=str)[:300]) if isinstance(r, dict) else (bool(r), "")

    def delete_item(self, item, permanent):
        return bool(item["_obj"].delete(permanent=permanent))

    def user(self, name):
        u = self.gis.users.get(name)
        if u is None:
            return None
        return {"username": u.username, "email": getattr(u, "email", ""), "idp": getattr(u, "idpUsername", ""),
                "last_login": getattr(u, "lastLogin", -1), "created": getattr(u, "created", None),
                "disabled": bool(getattr(u, "disabled", False)), "_obj": u}

    def user_items(self, user):
        u = user["_obj"]
        ids = [i.id for i in u.items(max_items=10000)]
        for f in u.folders or []:
            ids += [i.id for i in u.items(folder=f, max_items=10000)]
        return ids

    def groups_owned(self, user):
        return [g.id for g in self.gis.groups.search(query=f'owner:"{user["username"]}"', max_groups=1000)
                if norm(g.owner) == norm(user["username"])]

    def delete_group(self, gid):
        return bool(self.gis.groups.get(gid).delete())

    def delete_user(self, user):
        return bool(user["_obj"].delete())


def lifeboat_recheck(owners, ledger_db, items=None, layer_checks=True):
    """Checks again (tools/lifeboat_check.py --recheck): every item, in every year, of these owners, with their account
    checks; and, separately, just these items. layer_checks=False skips feature services' layer structure, counts and
    first features (--no-layer-checks). Returns the run ids."""
    import lifeboat_check
    runs, extra = [], ([] if layer_checks else ["--no-layer-checks"])
    if owners:
        runs.append(lifeboat_check.main(["--owners", ",".join(owners), "--recheck", "--db", ledger_db] + extra)[0])
    if items:
        runs.append(lifeboat_check.main(["--items", ",".join(items), "--recheck", "--db", ledger_db] + extra)[0])
    return runs


ACTION_COLUMNS = ["set_id", "run_id", "phase", "target_kind", "target_id", "title", "owner", "item_type", "feature_gb", "file_gb",
                  "lifeboat_state", "action", "result", "message", "acted_at", "path", "evidence_sha256", "before_state"]


def ensure_columns(con):
    con.execute("ALTER TABLE DELETE_Action ADD COLUMN IF NOT EXISTS path VARCHAR")
    con.execute("ALTER TABLE DELETE_Action ADD COLUMN IF NOT EXISTS evidence_sha256 VARCHAR")
    con.execute("ALTER TABLE DELETE_Action ADD COLUMN IF NOT EXISTS before_state VARCHAR")   # make-private / disable: for undo
    con.execute("ALTER TABLE DELETE_Set ADD COLUMN IF NOT EXISTS operation VARCHAR")         # delete, make-private, disable


def refuse(msg):
    raise SystemExit(f"REFUSED: {msg} Nothing was changed.")


def preflight(set_id, csv_path, ledger_db, serve, confirm, today, operations, run_id=None, now=None, phase="live"):
    """The checks every live run makes first, then the Entra recheck of the set's owners (recheck_owners). Returns
    (kind, rows, facts), the facts with this run's recheck applied."""
    from delete_ledger import connect, read_set_file
    if confirm != set_id:
        refuse(f"--confirm must repeat the set id ({set_id}).")
    kind, _, rows, sha = read_set_file(csv_path)
    with connect(ledger_db) as con:
        ensure_columns(con)
        s = con.execute("SELECT kind, source_sha256, COALESCE(operation, 'delete') FROM DELETE_Set WHERE set_id = ?", [set_id]).fetchone()
        if not s:
            refuse(f"no set {set_id} in the ledger.")
        if s[1] != sha:
            refuse("this file is not the one recorded for the set (its SHA-256 differs).")
        if s[2] not in operations:
            refuse(f"set {set_id} was recorded for the operation {s[2]}, not {' or '.join(operations)}.")
        if not con.execute("SELECT 1 FROM DELETE_Action WHERE set_id = ? AND phase = 'dry-run' AND CAST(acted_at AS DATE) = ?",
                           [set_id, today]).fetchone():
            refuse("no dry run of this set today. Run delete_ledger.py dry-run first.")
    facts, _ = recheck_owners(set_owners(kind, rows), facts_for(serve), ledger_db, set_id, run_id, phase,
                              now or datetime.datetime.combine(today, datetime.datetime.now().time()))
    return kind, rows, facts


class Progress(list):
    """A run's rows, each written the moment it is recorded (the maintainer, 7 December 2026: "I want the script to write
    out as it goes, not just at the end, and I want to see results in the console so I know it's running"): a line on
    the screen, a row in the results CSV and a row in the ledger (DELETE_Action, append-only). A run that stops part way
    leaves every row it reached."""

    def __init__(self, ledger_db, out_dir):
        super().__init__()
        self.ledger_db, self.path_csv = ledger_db, os.path.join(out_dir, "results.csv")
        with open(self.path_csv, "w", newline="", encoding="utf-8") as f:
            csv.DictWriter(f, fieldnames=ACTION_COLUMNS).writeheader()

    def append(self, o):
        from delete_ledger import connect
        with connect(self.ledger_db) as con:
            ensure_columns(con)
            con.execute(f"INSERT INTO DELETE_Action ({', '.join(ACTION_COLUMNS)}) VALUES ({', '.join('?' * len(ACTION_COLUMNS))})",
                        [o.get(c) for c in ACTION_COLUMNS])
            if ledger_pg.wanted(self.ledger_db):   # and into Postgres, at most once a minute (D-0182, 3A)
                ledger_pg.push(con, now=False)
        with open(self.path_csv, "a", newline="", encoding="utf-8") as f:
            csv.DictWriter(f, fieldnames=ACTION_COLUMNS).writerow({c: o.get(c) for c in ACTION_COLUMNS})
        super().append(o)
        what = f"{o.get('target_kind')} {o.get('target_id')}" + (f" \"{o['title']}\"" if o.get("title") else "")
        print(f"  [{len(self)}] {what} ({o.get('owner') or ''}): {o.get('result')}: {o.get('message') or ''}", flush=True)


def save(out, ledger_db, out_dir, set_id, run_id):
    """The run's summary: its rows are already in DELETE_Action and its results CSV (Progress)."""
    path_csv = out.path_csv
    tally = {}
    for o in out:
        tally[o["result"]] = tally.get(o["result"], 0) + 1
    print(f"Run {run_id} of set {set_id}: " + ", ".join(f"{v} {k}" for k, v in sorted(tally.items())) + f". Results: {path_csv}")


OVERRIDABLE = ("notice", "week", "current-owner")   # 1A, kubernetes-config#241; a failed recheck never (2A)


def run(set_id, csv_path, ledger_db, serve, confirm, agol=None, recheck=lifeboat_recheck, now=None, cap=DEFAULT_CAP,
        limit=None, permanent=False, protected=None, out_dir=None, overrides=(), layer_checks=True):
    """Runs a delete set. Returns the result rows. agol: an ArcGIS (or a fake); None signs in as the maintainer.
    layer_checks=False: the Lifeboat recheck skips feature services' layer checks (Dan, 8 December 2026: ancient
    accounts whose layers cannot have changed since the sweep checked them in full)."""
    from delete_ledger import connect
    now = now or datetime.datetime.now()
    today = now.date()
    overrides = tuple(overrides or ())
    bad = [o for o in overrides if o not in OVERRIDABLE]
    if bad:
        refuse(f"cannot override {', '.join(bad)}: only {', '.join(OVERRIDABLE)} (a failed Lifeboat recheck never).")
    run_id = f"{now:%Y%m%d-%H%M%S}-live"
    kind, rows, facts = preflight(set_id, csv_path, ledger_db, serve, confirm, today, ("delete",), run_id, now)
    with connect(ledger_db) as con:
        deprecated = {t: at for t, at in con.execute(
            "SELECT target_id, MAX(acted_at) FROM DELETE_Action WHERE set_id = ? AND phase = 'deprecate' AND result = 'made private' "
            "GROUP BY 1", [set_id]).fetchall()}
    protected = db.protected_accounts if protected is None else protected
    if limit:
        rows = rows[:limit]

    if agol is None:
        agol = ArcGIS(db.agol_gis(personal=True))
    out_dir = out_dir or os.path.join(db.reports_dir(), "runs", run_id)
    os.makedirs(out_dir, exist_ok=True)

    # what is in the set, read again from ArcGIS Online
    accounts = {}   # owner (lower) -> {"user": live account or None, "items": [item ids], "row": set row or None}
    if kind == "items":
        for r in rows:
            accounts.setdefault(norm(r.get("owner")), {"name": r.get("owner"), "items": [], "row": None})["items"].append(r["item_id"])
    else:
        for r in rows:
            accounts[norm(r.get("user") or r.get("key"))] = {"name": r.get("user") or r.get("key"), "items": None, "row": r}
    for k, a in accounts.items():
        a["user"] = agol.user(a["name"]) if a["name"] else None
        if a["items"] is None:
            a["items"] = agol.user_items(a["user"]) if a["user"] else []

    # the Lifeboat again: whole accounts where the account check matters (an account set, or an owner not in Entra, who
    # may take the unreachable path), else just the set's items (an owner in Entra is on the normal path whatever)
    whole = [a["name"] for k, a in accounts.items() if a["name"] and (kind == "accounts" or facts.account(k).get("classification") == NOT_IN_ENTRA)]
    just = [i for k, a in accounts.items() if a["name"] not in whole for i in a["items"]]
    print(f"checking the Lifeboat again: {len(whole)} whole accounts, {len(just)} items ...")
    if not layer_checks:
        print("LAYER CHECKS OFF for this run's Lifeboat recheck: feature services' structure, counts and first features are "
              "not compared (recorded in each item's evidence)")
    lb_runs = recheck(whole, ledger_db, items=just, **({} if layer_checks else {"layer_checks": False}))
    lb_runs = [lb_runs] if isinstance(lb_runs, str) else list(lb_runs)
    with duckdb.connect(ledger_db, read_only=True) as lc:
        has = lambda t: lc.execute("SELECT 1 FROM information_schema.tables WHERE table_name = ?", [t]).fetchone()
        within = "run_id IN (SELECT UNNEST(?))"
        checks = {i: (p, e) for i, p, e in lc.execute(f"SELECT item_id, passed, evidence_sha256 FROM LIFEBOAT_Check WHERE {within}", [lb_runs]).fetchall()}
        acheck = {norm(a): (c, e) for a, c, e in lc.execute(f"SELECT account, complete, evidence_sha256 FROM LIFEBOAT_AccountCheck WHERE {within}", [lb_runs]).fetchall()} \
            if has("LIFEBOAT_AccountCheck") else {}
        gcheck = {g: (i, e) for g, i, e in lc.execute(f"SELECT group_id, in_lifeboat, evidence_sha256 FROM LIFEBOAT_GroupCheck WHERE {within}", [lb_runs]).fetchall()} \
            if has("LIFEBOAT_GroupCheck") else {}
    if overrides:
        print(f"OVERRIDES for this run: {', '.join(overrides)} (recorded on every row they change)")

    out, changes = Progress(ledger_db, out_dir), [0]

    def record(kind_, tid, title, owner, typ, state, action, result, message, phase, path, ev):
        out.append(dict(zip(ACTION_COLUMNS, [set_id, run_id, phase, kind_, tid, title, owner, typ, 0.0, 0.0, state, action, result,
                                             message + entra_note(facts, owner), datetime.datetime.now(), path, ev])))

    def allowed():
        if changes[0] >= cap:
            return False
        changes[0] += 1
        return True

    for k, a in accounts.items():
        u = a["user"]
        if u is None and kind == "accounts":
            record("account", a["name"], "", a["name"], "account", "", "none", "skipped", "account no longer in ArcGIS Online", "live", "", None)
            continue
        if k in protected() or (facts.account(k).get("protected") or "").strip() not in ("", "None", "false", "False"):
            for iid in a["items"]:
                record("item", iid, "", a["name"], "", "", "none", "skipped", "owner's account is protected", "live", "", None)
            if kind == "accounts":
                record("account", a["name"], "", a["name"], "account", "", "none", "skipped", "protected account", "live", "", None)
            continue
        if facts.current(k) and "current-owner" not in overrides:
            for iid in a["items"]:
                record("item", iid, "", a["name"], "", "", "none", "skipped", "the owner is current on this run's Entra recheck", "live", "", None)
            if kind == "accounts":
                record("account", a["name"], "", a["name"], "account", "", "none", "skipped", "current on this run's Entra recheck", "live", "", None)
            continue
        if facts.hold(k):   # never overridden: only owners known for certain to be gone
            for iid in a["items"]:
                record("item", iid, "", a["name"], "", "", "none", "skipped", "the owner is " + facts.hold(k), "live", "", None)
            if kind == "accounts":
                record("account", a["name"], "", a["name"], "account", "", "none", "skipped", facts.hold(k), "live", "", None)
            continue
        live_items = {iid: agol.item(iid) for iid in a["items"]}
        complete, a_ev = acheck.get(k, (None, None))
        ok, why = unreachable(a["name"], facts, today, live=u)
        if ok:
            deps = current_dependents(a["items"], {i: (it or {}).get("groups", []) for i, it in live_items.items()}, facts, deleting=a["items"])
            if deps:
                ok, why = False, ["someone current depends on it: " + "; ".join(deps[:5])]
        path = "unreachable" if ok else "normal"
        notice_over = facts.account(k).get("status") == NOTICE_OVER
        note = "" if ok else "normal path (" + "; ".join(why) + ")"
        used = ["current-owner"] if facts.current(k) else []   # the overrides this account's rows rely on

        # items that stay (copy not confirmed, or delete protection): an item one of them uses stays too (D-0196)
        staying = {iid for iid, it in live_items.items() if it is not None and (it["protected"] or not checks.get(iid, (None,))[0])}
        all_gone = True
        for iid, it in live_items.items():
            passed, ev = checks.get(iid, (None, None))
            state = "confirmed" if passed else "not confirmed" if passed is False else "not checked"
            if it is None:
                record("item", iid, "", a["name"], "", state, "none", "gone", "no longer in ArcGIS Online", "live", path, ev)
                continue
            title, typ = it["title"], it["type"]
            if norm(it["owner"]) != k:
                all_gone = False
                record("item", iid, title, it["owner"], typ, state, "none", "skipped", f"owner is now {it['owner']}", "live", path, ev)
                continue
            if it["protected"]:
                all_gone = False
                record("item", iid, title, a["name"], typ, state, "none", "skipped", "delete protection is on (not removed by this tool)", "live", path, ev)
                continue
            if not passed:
                all_gone = False
                record("item", iid, title, a["name"], typ, state, "none", "skipped", "Lifeboat backup not confirmed in this run's recheck", "live", path, ev)
                continue
            users = [x for x in facts.used_by.get(iid, []) if x in staying]
            if users:
                all_gone = False
                record("item", iid, title, a["name"], typ, state, "none", "skipped",
                       "used by an item of the owner's that stays: " + ", ".join(users[:5]), "live", path, ev)
                continue
            if path == "normal":
                if not notice_over and "notice" in overrides:
                    used = sorted(set(used) | {"notice"})
                if not notice_over and "notice" not in overrides:
                    all_gone = False
                    record("item", iid, title, a["name"], typ, state, "none", "skipped", "the 30-day notice is not over; " + note, "live", path, ev)
                    continue
                at = deprecated.get(iid)
                if at is None and "week" in overrides:
                    used = sorted(set(used) | {"week"})
                elif at is None:
                    all_gone = False
                    if not allowed():
                        record("item", iid, title, a["name"], typ, state, "make private", "not reached", f"the run's cap ({cap})", "deprecate", path, ev)
                        continue
                    try:
                        agol.make_private(it)
                        record("item", iid, title, a["name"], typ, state, "make private", "made private",
                               f"delete on or after {(now + datetime.timedelta(days=DEPRECATE_DAYS)):%Y-%m-%d}; " + note, "deprecate", path, ev)
                    except Exception as e:
                        record("item", iid, title, a["name"], typ, state, "make private", "failed", str(e)[:500], "deprecate", path, ev)
                    continue
                if at is not None and now - at < datetime.timedelta(days=DEPRECATE_DAYS) and "week" in overrides:
                    used = sorted(set(used) | {"week"})
                elif now - at < datetime.timedelta(days=DEPRECATE_DAYS) if at is not None else False:
                    all_gone = False
                    record("item", iid, title, a["name"], typ, state, "none", "waiting",
                           f"made private {at:%Y-%m-%d}; delete on or after {(at + datetime.timedelta(days=DEPRECATE_DAYS)):%Y-%m-%d}", "live", path, ev)
                    continue
                if at is not None and it["access"] != "private" and "week" not in overrides:
                    all_gone = False
                    record("item", iid, title, a["name"], typ, state, "none", "skipped", f"shared again since it was made private ({it['access']})", "live", path, ev)
                    continue
            if k in protected():   # read again just before the change
                all_gone = False
                record("item", iid, title, a["name"], typ, state, "none", "skipped", "owner's account is protected", "live", path, ev)
                continue
            if not allowed():
                all_gone = False
                record("item", iid, title, a["name"], typ, state, "delete", "not reached", f"the run's cap ({cap})", "live", path, ev)
                continue
            try:
                can, detail = agol.can_delete(it)
                if not can:
                    all_gone = False
                    record("item", iid, title, a["name"], typ, state, "delete", "skipped", "ArcGIS Online says it cannot be deleted: " + detail, "live", path, ev)
                    continue
                done = agol.delete_item(it, permanent)
                all_gone &= done
                record("item", iid, title, a["name"], typ, state, "delete", "deleted" if done else "failed",
                       ("permanently" if permanent else "to the recycle bin") + ("" if ok or "week" in used else "; after the week")
                       + (f"; OVERRIDDEN: {', '.join(used)}" if used else ""), "live", path, ev)
            except Exception as e:
                all_gone = False
                record("item", iid, title, a["name"], typ, state, "delete", "failed", str(e)[:500], "live", path, ev)

        if kind != "accounts":
            continue
        # the account itself: only once it owns nothing, after its groups (each in the Lifeboat)
        if path == "normal" and not notice_over and "notice" not in overrides:
            record("account", a["name"], "", a["name"], "account", "", "none", "skipped", "the 30-day notice is not over; " + note, "live", path, a_ev)
            continue
        if not all_gone or agol.user_items(u):
            record("account", a["name"], "", a["name"], "account", "", "none", "skipped", "it still owns items", "live", path, a_ev)
            continue
        if complete is not True:
            record("account", a["name"], "", a["name"], "account", "", "none", "skipped",
                   "Lifeboat account check not complete" if complete is False else "Lifeboat account not checked", "live", path, a_ev)
            continue
        owned = agol.groups_owned(u)
        missing = [g for g in owned if not gcheck.get(g, (False,))[0]]
        if missing:
            record("account", a["name"], "", a["name"], "account", "", "none", "skipped",
                   f"owns {len(missing)} group(s) not confirmed in the Lifeboat: {', '.join(missing[:5])}", "live", path, a_ev)
            continue
        failed = False
        for g in owned:
            if not allowed():
                failed = True
                record("group", g, "", a["name"], "group", "in the Lifeboat", "delete", "not reached", f"the run's cap ({cap})", "live", path, gcheck[g][1])
                continue
            try:
                done = agol.delete_group(g)
                failed |= not done
                record("group", g, "", a["name"], "group", "in the Lifeboat", "delete", "deleted" if done else "failed", "", "live", path, gcheck[g][1])
            except Exception as e:
                failed = True
                record("group", g, "", a["name"], "group", "in the Lifeboat", "delete", "failed", str(e)[:500], "live", path, gcheck[g][1])
        if failed or k in protected() or not allowed():
            record("account", a["name"], "", a["name"], "account", "", "none", "skipped",
                   "a group was not deleted" if failed else "protected" if k in protected() else f"the run's cap ({cap})", "live", path, a_ev)
            continue
        try:
            done = agol.delete_user(u)
            record("account", a["name"], "", a["name"], "account", "", "delete", "deleted" if done else "failed",
                   "no items and no groups left" if not a["items"] else "every item deleted", "live", path, a_ev)
        except Exception as e:
            record("account", a["name"], "", a["name"], "account", "", "delete", "failed", str(e)[:500], "live", path, a_ev)

    save(out, ledger_db, out_dir, set_id, run_id)
    return out


# ---- make-private and disable (kubernetes-config#239; decided 7 December 2026, 1A 2A 3A 4A 5A) ----------------------
# Both are reversible, so neither needs a Lifeboat backup or the 30-day notice (3A); each still needs its dry run and
# the go-ahead in chat for that set and run, and records the same audit trail as a delete, plus the state before, which
# `undo` puts back.

SHARED = ("org", "public")   # 2A: every item shared with the organization or the public; groups are kept (1A)


def latest_account_checks(ledger_db):
    with duckdb.connect(ledger_db, read_only=True) as c:
        if not c.execute("SELECT 1 FROM information_schema.tables WHERE table_name = 'LIFEBOAT_AccountCheck'").fetchone():
            return {}
        return {norm(a): (ok, e) for a, ok, e in c.execute(
            "SELECT account, complete, evidence_sha256 FROM LIFEBOAT_AccountCheck "
            "QUALIFY ROW_NUMBER() OVER (PARTITION BY lower(account) ORDER BY verified_at DESC) = 1").fetchall()}


def run_op(set_id, csv_path, ledger_db, serve, confirm, operation, agol=None, now=None, cap=DEFAULT_CAP, limit=None,
           protected=None, out_dir=None, read_all=False):
    """Runs a make-private or disable set. disable also makes the account's content private first (4A).

    Built to be run again and again on a large set (kubernetes-config#239, scale-up): each run skips what an earlier run
    of the set already did (and has not been undone), stops at --cap changes, and the next run carries on from there. For an
    accounts set it reads from ArcGIS Online only the items the newest item report in the site's database shows shared
    with the organization or the public (read_all reads every item instead); each is read again before it is changed."""
    from delete_ledger import connect
    now = now or datetime.datetime.now()
    run_id = f"{now:%Y%m%d-%H%M%S}-{operation}"
    kind, rows, facts = preflight(set_id, csv_path, ledger_db, serve, confirm, now.date(), (operation,), run_id, now, operation)
    protected = db.protected_accounts if protected is None else protected
    if kind == "items" and operation == "disable":
        refuse("a disable set lists accounts, not items.")
    rows = rows[:limit] if limit else rows
    with connect(ledger_db) as con:
        done = {t for t, r in con.execute(
            """SELECT target_id, result FROM DELETE_Action WHERE set_id = ? AND phase IN ('live', 'undo')
               AND result IN ('made private', 'disabled', 'shared again', 'enabled')
               QUALIFY ROW_NUMBER() OVER (PARTITION BY target_id ORDER BY acted_at DESC) = 1""", [set_id]).fetchall()
                if r in ("made private", "disabled")}
    agol = agol or ArcGIS(db.agol_gis(personal=True))
    out_dir = out_dir or os.path.join(db.reports_dir(), "runs", run_id)
    os.makedirs(out_dir, exist_ok=True)
    checks = latest_account_checks(ledger_db)
    out, changes, full, earlier = Progress(ledger_db, out_dir), [0], [False], [0]
    from_report = kind == "accounts" and not read_all and facts.shared_items is not None
    source = f"the item report {facts.item_report}" if from_report else "ArcGIS Online (every item)"

    def record(kind_, tid, title, owner, typ, action, result, message, path="", ev=None, before=None):
        out.append({"set_id": set_id, "run_id": run_id, "phase": "live", "target_kind": kind_, "target_id": tid, "title": title,
                    "owner": owner, "item_type": typ, "feature_gb": 0.0, "file_gb": 0.0, "lifeboat_state": "", "action": action,
                    "result": result, "message": message + entra_note(facts, owner), "acted_at": datetime.datetime.now(), "path": path,
                    "evidence_sha256": ev,
                    "before_state": json.dumps(before) if before is not None else None})

    def allowed():
        if changes[0] >= cap:
            full[0] = True
            return False
        changes[0] += 1
        return True

    accounts = {}
    for r in rows:
        name = r.get("owner") if kind == "items" else (r.get("user") or r.get("key"))
        a = accounts.setdefault(norm(name), {"name": name, "items": [] if kind == "items" else None})
        if kind == "items":
            a["items"].append(r["item_id"])
    for k, a in accounts.items():
        if full[0]:
            break
        if operation == "disable" and a["name"] in done:   # disabled by an earlier run, its content made private before it
            earlier[0] += 1
            continue
        ok_, ev = checks.get(k, (None, None))
        path = "unreachable" if unreachable(a["name"], facts, now.date())[0] else "normal"
        if k in protected() or (facts.account(k).get("protected") or "").strip() not in ("", "None", "false", "False"):
            record("account", a["name"], "", a["name"], "account", "none", "skipped", "protected account", path, ev)
            continue
        if facts.current(k):
            record("account", a["name"], "", a["name"], "account", "none", "skipped", "current on this run's Entra recheck", path, ev)
            continue
        if facts.hold(k):
            record("account", a["name"], "", a["name"], "account", "none", "skipped", facts.hold(k), path, ev)
            continue
        ids = a["items"] if a["items"] is not None else (facts.shared_items.get(k, []) if from_report else None)
        todo = [i for i in ids if i not in done] if ids is not None else None
        if todo is not None:
            earlier[0] += len(ids) - len(todo)
        if operation == "make-private" and todo == [] and a["items"] is None:
            if not ids:
                record("account", a["name"], "", a["name"], "account", "none", "unchanged",
                       f"nothing shared with the organization or the public on {source}", path, ev)
            continue
        u = agol.user(a["name"])
        if u is None:
            record("account", a["name"], "", a["name"], "account", "none", "gone", "account no longer in ArcGIS Online", path, ev)
            continue
        for iid in (todo if todo is not None else [i for i in agol.user_items(u) if i not in done]):
            it = agol.item(iid)
            if it is None:
                record("item", iid, "", a["name"], "", "none", "gone", "no longer in ArcGIS Online", path)
                continue
            if norm(it["owner"]) != k:
                record("item", iid, it["title"], it["owner"], it["type"], "none", "skipped", f"owner is now {it['owner']}", path)
                continue
            before = {"access": it["access"], "groups": it["groups"]}
            if it["access"] not in SHARED:
                record("item", iid, it["title"], a["name"], it["type"], "none", "unchanged", f"already {it['access']}", path, before=before)
                continue
            if k in protected():
                record("item", iid, it["title"], a["name"], it["type"], "make private", "skipped", "protected account", path, before=before)
                continue
            if not allowed():
                break
            try:
                agol.make_private(it)
                record("item", iid, it["title"], a["name"], it["type"], "make private", "made private",
                       f"was {it['access']}; groups kept ({len(it['groups'])})", path, before=before)
            except Exception as e:
                record("item", iid, it["title"], a["name"], it["type"], "make private", "failed", str(e)[:500], path, before=before)
        if operation != "disable" or full[0]:   # at the cap part way through its items, the account waits for the next run
            continue
        before = {"disabled": u.get("disabled", False)}
        if u.get("disabled"):
            record("account", a["name"], "", a["name"], "account", "none", "unchanged", "already disabled", path, ev, before)
        elif k in protected():
            record("account", a["name"], "", a["name"], "account", "disable", "skipped", "protected account", path, ev, before)
        elif not allowed():
            break
        else:
            try:
                ok = agol.disable_user(u)
                record("account", a["name"], "", a["name"], "account", "disable", "disabled" if ok else "failed", "", path, ev, before)
            except Exception as e:
                record("account", a["name"], "", a["name"], "account", "disable", "failed", str(e)[:500], path, ev, before)
    save(out, ledger_db, out_dir, set_id, run_id)
    print(f"Run {run_id} of {operation} set {set_id}: {changes[0]} changes; {earlier[0]} done by earlier runs, skipped; "
          f"items read from {source}. " + (f"Stopped at the cap ({cap}): run it again to carry on." if full[0] else "The set is finished."))
    return out


def undo(set_id, run_id, ledger_db, confirm, agol=None, now=None, out_dir=None):
    """Puts back what a make-private or disable run changed (5A): each item shared again as it was recorded, each account
    enabled again. Skips anything changed since (gone, owner changed, shared again already). Recorded as phase undo."""
    from delete_ledger import connect
    now = now or datetime.datetime.now()
    if confirm != set_id:
        refuse(f"--confirm must repeat the set id ({set_id}).")
    with connect(ledger_db) as con:
        ensure_columns(con)
        done = con.execute("SELECT target_kind, target_id, owner, result, before_state FROM DELETE_Action WHERE set_id = ? AND run_id = ? "
                           "AND phase = 'live' AND result IN ('made private', 'disabled') ORDER BY target_kind DESC", [set_id, run_id]).fetchall()
        undone = {t for (t,) in con.execute("SELECT target_id FROM DELETE_Action WHERE set_id = ? AND phase = 'undo' AND message LIKE ? "
                                            "AND result IN ('shared again', 'enabled')", [set_id, f"run {run_id}%"]).fetchall()}
    if not done:
        refuse(f"run {run_id} of set {set_id} made nothing private and disabled nothing.")
    agol = agol or ArcGIS(db.agol_gis(personal=True))
    undo_id = f"{now:%Y%m%d-%H%M%S}-undo"
    out_dir = out_dir or os.path.join(db.reports_dir(), "runs", undo_id)
    os.makedirs(out_dir, exist_ok=True)
    out = Progress(ledger_db, out_dir)

    def record(kind_, tid, owner, action, result, message):
        out.append({"set_id": set_id, "run_id": undo_id, "phase": "undo", "target_kind": kind_, "target_id": tid, "owner": owner,
                    "action": action, "result": result, "message": f"run {run_id}: {message}", "acted_at": datetime.datetime.now()})

    for kind_, tid, owner, result, before in done:
        before = json.loads(before or "{}")
        if tid in undone:
            record(kind_, tid, owner, "none", "skipped", "undone already")
            continue
        try:
            if kind_ == "account":   # accounts first (ORDER BY target_kind DESC), so their items can be shared again
                u = agol.user(tid)
                if u is None:
                    record(kind_, tid, owner, "none", "gone", "account no longer in ArcGIS Online")
                elif not u.get("disabled"):
                    record(kind_, tid, owner, "none", "skipped", "enabled already")
                else:
                    record(kind_, tid, owner, "enable", "enabled" if agol.enable_user(u) else "failed", "")
                continue
            it = agol.item(tid)
            if it is None:
                record(kind_, tid, owner, "none", "gone", "no longer in ArcGIS Online")
            elif norm(it["owner"]) != norm(owner):
                record(kind_, tid, owner, "none", "skipped", f"owner is now {it['owner']}")
            elif it["access"] != "private":
                record(kind_, tid, owner, "none", "skipped", f"shared already ({it['access']})")
            else:
                agol.set_access(it, before["access"])
                record(kind_, tid, owner, "share again", "shared again", f"as {before['access']}, as recorded")
        except Exception as e:
            record(kind_, tid, owner, "undo", "failed", str(e)[:500])
    save(out, ledger_db, out_dir, set_id, undo_id)
    return out
