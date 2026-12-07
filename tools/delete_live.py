"""The live delete step (kubernetes-config#237): runs one recorded, approved set of the deletion ledger against
ArcGIS Online.

**Only on the maintainer's written go-ahead in chat for this set and this run** (CLAUDE.md, "Deleting", hard rule).
Nothing in this file is called by the pipeline, the cluster or the site; it runs only from `delete_ledger.py live`,
typed by hand on the maintainer's workstation, signed in with his ArcGIS Pro sign-in (agol_db.agol_gis(personal=True)).

It refuses unless:
  - the set is recorded (delete_ledger.py new-set), the file given is that file (same SHA-256), and today's dry run of it
    exists;
  - --confirm repeats the set id;
  - the copy of the site's database (--serve) was built from today's Entra lookup (rule 6: snapshots go stale).

Then, in order:
  1  the Lifeboat is checked again for every owner in the set (tools/lifeboat_check.py --owners --recheck, every year),
     and only this run's results count;
  2  each account takes one of two paths (CLAUDE.md, "Deleting", rule 2; decided 7 December 2026, 1A 2A 3A 4A):
       unreachable  not in Entra, no supervisor ever recorded, only TAMU addresses, no sign-in for LONG_GONE_YEARS
                    (never signed in: created that long ago), the Lifeboat account check complete, and nobody current
                    depending on its content: deleted in this run, with no week and no 30-day notice;
       normal       the 30-day notice must be over (status "listed for removal"); the items are made private (their
                    groups kept) and recorded, and a run at least DEPRECATE_DAYS later deletes those still private;
  3  each item is read again from ArcGIS Online: gone, owner changed, delete protection, or a failed recheck skip it;
     items go to the organization's recycle bin unless --permanent;
  4  accounts (account sets): deleted only once they own no items, after the groups they own are deleted, and only if
     each of those groups is in the Lifeboat. Content is never reassigned.

Every target gets a DELETE_Action row (phase deprecate or live: what was done, the result, the path and the evidence
it relied on) and a line in reports/runs/<run id>/delete-results.csv. The protected list is read again before each
change. At most --cap changes per run.
"""
import csv
import datetime
import json
import os
import sys

import duckdb

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import agol_db as db  # noqa: E402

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


class Facts:
    """What the site's database knows about accounts and items, from a copy of agol-serve.duckdb."""

    def __init__(self, serve_path):
        con = duckdb.connect(serve_path, read_only=True)
        tabs = {r[0] for r in con.execute("SELECT table_name FROM information_schema.tables").fetchall()}
        self.accounts = {}
        for row in con.execute("SELECT key, user, email, classification, status, supervisor, protected, last_login, joined "
                               "FROM DASH_Account").fetchall():
            k = dict(zip(["key", "user", "email", "classification", "status", "supervisor", "protected", "last_login", "joined"], row))
            self.accounts[norm(k["user"] or k["key"])] = k
        self.supervised = set()   # addresses with a supervisor ever recorded (HIST_Supervisors keeps every sighting)
        if "HIST_Supervisors" in tabs:
            self.supervised = {norm(u) for (u,) in con.execute(
                "SELECT DISTINCT UserEmail FROM HIST_Supervisors WHERE COALESCE(TRIM(ManagerEmail), '') <> ''").fetchall()}
        self.used_by, self.item_owner, self.item_groups = {}, {}, {}
        if "LIFEBOAT_Check" in tabs:
            for iid, owner, detail, gids in con.execute(
                    "SELECT item_id, item_owner, detail, group_ids FROM LIFEBOAT_Check "   # "owner" there is a test, not a name
                    "QUALIFY ROW_NUMBER() OVER (PARTITION BY item_id ORDER BY checked_at DESC) = 1").fetchall():
                self.item_owner[iid] = owner
                self.item_groups[iid] = json.loads(gids) if gids else []
                for d in (json.loads(detail or "{}").get("depends_on") or []):
                    self.used_by.setdefault(d, []).append(iid)
        self.group_members = {}
        if "AGOL_Group" in tabs:
            for gid, members in con.execute("SELECT group_id, members FROM AGOL_Group "
                                            "QUALIFY ROW_NUMBER() OVER (PARTITION BY group_id ORDER BY read_at DESC) = 1").fetchall():
                self.group_members[gid] = json.loads(members or "null") or []
        self.lookup_day = None
        if "_meta" in tabs:
            stamps = [v.rsplit(" at ", 1)[-1] for (v,) in con.execute("SELECT value FROM _meta WHERE key LIKE 'entra_ingested:%'").fetchall()]
            days = [datetime.date.fromisoformat(s[:10]) for s in stamps if len(s) >= 10]
            self.lookup_day = max(days) if days else None
        con.close()

    def account(self, user):
        return self.accounts.get(norm(user), {})

    def current(self, user):
        return self.account(user).get("classification") == "current"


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


def unreachable(user, facts, today, live=None, account_complete=None):
    """(True, []) when the account may skip the week and the notice; else (False, the conditions that fail).
    live: the account as read from ArcGIS Online now ({"email", "idp", "last_login", "created"}), else the site's copy.
    account_complete: this run's Lifeboat account check (None: not checked, a failure)."""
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
    if account_complete is not True:
        why.append("Lifeboat account check not complete" if account_complete is False else "Lifeboat account not checked")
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
                "last_login": getattr(u, "lastLogin", -1), "created": getattr(u, "created", None), "_obj": u}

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


def lifeboat_recheck(owners, ledger_db):
    """Checks these owners' items in every year again (tools/lifeboat_check.py); returns its run id."""
    import lifeboat_check
    run_id, _, _ = lifeboat_check.main(["--from-year", "2000", "--to-year", str(datetime.date.today().year),
                                        "--owners", ",".join(owners), "--recheck", "--db", ledger_db])
    return run_id


ACTION_COLUMNS = ["set_id", "run_id", "phase", "target_kind", "target_id", "title", "owner", "item_type", "feature_gb", "file_gb",
                  "lifeboat_state", "action", "result", "message", "acted_at", "path", "evidence_sha256"]


def ensure_columns(con):
    con.execute("ALTER TABLE DELETE_Action ADD COLUMN IF NOT EXISTS path VARCHAR")
    con.execute("ALTER TABLE DELETE_Action ADD COLUMN IF NOT EXISTS evidence_sha256 VARCHAR")


def refuse(msg):
    raise SystemExit(f"REFUSED: {msg} Nothing was changed.")


def run(set_id, csv_path, ledger_db, serve, confirm, agol=None, recheck=lifeboat_recheck, now=None, cap=DEFAULT_CAP,
        limit=None, permanent=False, protected=None, out_dir=None):
    """Runs the set. Returns the result rows. agol: an ArcGIS (or a fake); None signs in as the maintainer."""
    from delete_ledger import connect, read_set_file
    now = now or datetime.datetime.now()
    today = now.date()
    if confirm != set_id:
        refuse(f"--confirm must repeat the set id ({set_id}).")
    kind, _, rows, sha = read_set_file(csv_path)
    with connect(ledger_db) as con:
        ensure_columns(con)
        s = con.execute("SELECT kind, source_sha256 FROM DELETE_Set WHERE set_id = ?", [set_id]).fetchone()
        if not s:
            refuse(f"no set {set_id} in the ledger.")
        if s[1] != sha:
            refuse("this file is not the one recorded for the set (its SHA-256 differs).")
        if not con.execute("SELECT 1 FROM DELETE_Action WHERE set_id = ? AND phase = 'dry-run' AND CAST(acted_at AS DATE) = ?",
                           [set_id, today]).fetchone():
            refuse("no dry run of this set today. Run delete_ledger.py dry-run first.")
        deprecated = {t: at for t, at in con.execute(
            "SELECT target_id, MAX(acted_at) FROM DELETE_Action WHERE set_id = ? AND phase = 'deprecate' AND result = 'made private' "
            "GROUP BY 1", [set_id]).fetchall()}
    facts = Facts(serve)
    if facts.lookup_day != today:
        refuse(f"the site's database is from the Entra lookup of {facts.lookup_day}, not today. Copy today's with tools/fetch_site_db.py.")
    protected = db.protected_accounts if protected is None else protected
    if limit:
        rows = rows[:limit]

    if agol is None:
        agol = ArcGIS(db.agol_gis(personal=True))
    run_id = f"{now:%Y%m%d-%H%M%S}-live"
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

    print(f"checking the Lifeboat again for {len(accounts)} accounts ...")
    lb_run = recheck([a["name"] for a in accounts.values() if a["name"]], ledger_db)
    with duckdb.connect(ledger_db, read_only=True) as lc:
        checks = {i: (p, e) for i, p, e in lc.execute("SELECT item_id, passed, evidence_sha256 FROM LIFEBOAT_Check WHERE run_id = ?", [lb_run]).fetchall()}
        acheck = {norm(a): (c, e) for a, c, e in lc.execute("SELECT account, complete, evidence_sha256 FROM LIFEBOAT_AccountCheck WHERE run_id = ?", [lb_run]).fetchall()}
        gcheck = {g: (i, e) for g, i, e in lc.execute("SELECT group_id, in_lifeboat, evidence_sha256 FROM LIFEBOAT_GroupCheck WHERE run_id = ?", [lb_run]).fetchall()} \
            if lc.execute("SELECT 1 FROM information_schema.tables WHERE table_name = 'LIFEBOAT_GroupCheck'").fetchone() else {}

    out, changes = [], [0]

    def record(kind_, tid, title, owner, typ, state, action, result, message, phase, path, ev):
        out.append(dict(zip(ACTION_COLUMNS, [set_id, run_id, phase, kind_, tid, title, owner, typ, 0.0, 0.0, state, action, result,
                                             message, datetime.datetime.now(), path, ev])))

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
        live_items = {iid: agol.item(iid) for iid in a["items"]}
        complete, a_ev = acheck.get(k, (None, None))
        ok, why = unreachable(a["name"], facts, today, live=u, account_complete=complete)
        if ok:
            deps = current_dependents(a["items"], {i: (it or {}).get("groups", []) for i, it in live_items.items()}, facts, deleting=a["items"])
            if deps:
                ok, why = False, ["someone current depends on it: " + "; ".join(deps[:5])]
        path = "unreachable" if ok else "normal"
        notice_over = facts.account(k).get("status") == NOTICE_OVER
        note = "" if ok else "normal path (" + "; ".join(why) + ")"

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
            if path == "normal":
                if not notice_over:
                    all_gone = False
                    record("item", iid, title, a["name"], typ, state, "none", "skipped", "the 30-day notice is not over; " + note, "live", path, ev)
                    continue
                at = deprecated.get(iid)
                if at is None:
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
                if now - at < datetime.timedelta(days=DEPRECATE_DAYS):
                    all_gone = False
                    record("item", iid, title, a["name"], typ, state, "none", "waiting",
                           f"made private {at:%Y-%m-%d}; delete on or after {(at + datetime.timedelta(days=DEPRECATE_DAYS)):%Y-%m-%d}", "live", path, ev)
                    continue
                if it["access"] != "private":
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
                       ("permanently" if permanent else "to the recycle bin") + ("" if ok else "; after the week"), "live", path, ev)
            except Exception as e:
                all_gone = False
                record("item", iid, title, a["name"], typ, state, "delete", "failed", str(e)[:500], "live", path, ev)

        if kind != "accounts":
            continue
        # the account itself: only once it owns nothing, after its groups (each in the Lifeboat)
        if path == "normal" and not notice_over:
            record("account", a["name"], "", a["name"], "account", "", "none", "skipped", "the 30-day notice is not over; " + note, "live", path, a_ev)
            continue
        if not all_gone or agol.user_items(u):
            record("account", a["name"], "", a["name"], "account", "", "none", "skipped", "it still owns items", "live", path, a_ev)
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

    with connect(ledger_db) as con:
        ensure_columns(con)
        con.executemany(f"INSERT INTO DELETE_Action ({', '.join(ACTION_COLUMNS)}) VALUES ({', '.join('?' * len(ACTION_COLUMNS))})",
                        [[o[c] for c in ACTION_COLUMNS] for o in out])
    path_csv = os.path.join(out_dir, "delete-results.csv")
    with open(path_csv, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=ACTION_COLUMNS)
        w.writeheader()
        w.writerows(out)
    tally = {}
    for o in out:
        tally[o["result"]] = tally.get(o["result"], 0) + 1
    print(f"Run {run_id} of set {set_id}: " + ", ".join(f"{v} {k}" for k, v in sorted(tally.items())) + f". Results: {path_csv}")
    return out
