"""Tests of the live delete step (tools/delete_live.py) against a fake ArcGIS Online, a fake Entra lookup and made-up
data. Nothing here signs in anywhere. Run: .venv-web/Scripts/python.exe tests/test_delete_live.py"""
import datetime
import json
import os
import sys
import tempfile

import duckdb

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "tools")]
import delete_ledger  # noqa: E402
import delete_live  # noqa: E402

# today, not a fixed date: delete_live stamps each action (acted_at) with the clock, and the waits are counted from it
NOW = datetime.datetime.combine(datetime.date.today(), datetime.time(9, 0))
TODAY = NOW.date()
OLD = "2019-05-01"


def serve_db(path):
    c = duckdb.connect(path)
    c.execute("CREATE TABLE DASH_Account (key VARCHAR, user VARCHAR, email VARCHAR, classification VARCHAR, status VARCHAR, "
              "supervisor VARCHAR, protected VARCHAR, last_login VARCHAR, joined VARCHAR)")
    rows = [
        # key, email, class, status, supervisor, protected, last login, joined
        ("gone_tamu", "gone@tamu.edu", "not in Entra", "listed for removal", "", "", OLD, "2015-01-01"),  # made-up addresses: leak-check: allow
        ("gone_gmail", "gone@gmail.com", "not in Entra", "listed for removal", "", "", OLD, "2015-01-01"),  # made-up addresses: leak-check: allow
        ("gone_sup", "sup@tamu.edu", "not in Entra", "listed for removal", "", "", OLD, "2015-01-01"),  # made-up addresses: leak-check: allow
        ("recent_tamu", "recent@tamu.edu", "not in Entra", "listed for removal", "", "", "2025-06-01", "2015-01-01"),  # made-up addresses: leak-check: allow
        ("nca_tamu", "nca@tamu.edu", "no current affiliation", "listed for removal", "", "", OLD, "2015-01-01"),  # made-up addresses: leak-check: allow
        ("flagged_tamu", "flag@tamu.edu", "no current affiliation", "flagged", "", "", OLD, "2015-01-01"),  # made-up addresses: leak-check: allow
        ("used_tamu", "used@email.tamu.edu", "not in Entra", "listed for removal", "", "", OLD, "2015-01-01"),  # made-up addresses: leak-check: allow
        ("boss", "boss@tamu.edu", "current", "kept", "", "", "2026-12-01", "2010-01-01"),  # made-up addresses: leak-check: allow
        ("prot_tamu", "prot@tamu.edu", "not in Entra", "listed for removal", "", "protected by the maintainer", OLD, "2015-01-01"),  # made-up addresses: leak-check: allow
        ("empty_tamu", "empty@tamu.edu", "not in Entra", "listed for removal", "", "", None, "2016-01-01"),  # made-up addresses: leak-check: allow
    ]
    c.executemany("INSERT INTO DASH_Account VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", [(r[0], r[0], *r[1:]) for r in rows])
    SITE_CLASS.update({r[0]: r[2] for r in rows})
    c.execute("CREATE TABLE HIST_Supervisors (UserEmail VARCHAR, ManagerEmail VARCHAR)")
    c.execute("INSERT INTO HIST_Supervisors VALUES ('sup@tamu.edu', 'boss@tamu.edu'), ('gone@tamu.edu', '')")  # made-up addresses: leak-check: allow
    c.execute("CREATE TABLE LIFEBOAT_Check (item_id VARCHAR, owner BOOLEAN, item_owner VARCHAR, detail VARCHAR, group_ids VARCHAR, checked_at TIMESTAMP)")
    c.execute("INSERT INTO LIFEBOAT_Check VALUES ('bossmap', true, 'boss', ?, '[]', ?)", [json.dumps({"depends_on": ["used1"]}), NOW])
    c.execute("INSERT INTO LIFEBOAT_Check VALUES ('pv_view', false, 'gone_tamu', ?, '[]', ?)", [json.dumps({"depends_on": ["pv_src"]}), NOW])
    c.execute("CREATE TABLE AGOL_Group (group_id VARCHAR, members VARCHAR, read_at TIMESTAMP)")
    c.execute("INSERT INTO AGOL_Group VALUES ('g_cur', ?, ?)", [json.dumps(["boss", "gone_tamu"]), NOW])
    # the groups' recorded names: one current by its name, one that holds (affiliate only)
    c.execute("CREATE TABLE ENTRA_Group (group_id VARCHAR, name VARCHAR)")
    c.execute("INSERT INTO ENTRA_Group VALUES ('g-current', 'Affiliation - employee:staff:active@x'), ('g-affil', 'Affiliation - affiliate')")
    c.execute("CREATE TABLE _meta (key VARCHAR, value VARCHAR)")
    c.execute("INSERT INTO _meta VALUES ('entra_ingested:x', ?)", [f"/data/entra-inbox/x.csv at {TODAY} 06:41"])
    c.close()


SITE_CLASS = {}   # account -> its classification on the made-up site
ENTRA = {}        # account -> what the fake Entra recheck finds: {"found", "groups", "manager"}; else as the site says
ENTRA_CALLS = []


def fake_entra(members):
    """A made-up Graph lookup (TAMU_AGOL_EntraID.recheck's result), so nothing here signs in. "fail" in ENTRA raises;
    "throttle" lists those accounts as throttled."""
    ENTRA_CALLS.append(sorted(m["Username"].lower() for m in members))
    if ENTRA.get("fail"):
        raise RuntimeError("sign-in cancelled")
    rows = []
    for m in members:
        u = m["Username"].lower()
        site = SITE_CLASS.get(u)
        e = ENTRA.get(u) or {"found": site in ("current", "no current affiliation"), "groups": ["g-current"] if site == "current" else []}
        rows.append({"Username": m["Username"], "Email": m["Email"], "EmailsTried": f"{u}@tamu.edu",  # made-up addresses: leak-check: allow
                     "EntraID_Status": 1 if e["found"] else 0, "Groups": ", ".join(e.get("groups", [])),
                     "ManagerEmail": e.get("manager", ""), "UserDepartment": "", "WorkingEmail": ""})
    return {"rows": rows, "errors": list(ENTRA.get("throttle", [])), "unread": [], "group_names": {}}


class Fake:
    def __init__(self, items, users, groups_owned=None):
        self.items, self.users, self.owned = items, users, groups_owned or {}
        self.log = []

    def item(self, iid):
        it = self.items.get(iid)
        return dict(it, id=iid) if it else None

    def make_private(self, item):
        self.items[item["id"]]["access"] = "private"
        self.log.append(("private", item["id"]))

    def can_delete(self, item):
        return True, ""

    def delete_item(self, item, permanent):
        self.items.pop(item["id"])
        self.log.append(("delete", item["id"]))
        return True

    def user(self, name):
        return self.users.get(name.lower())

    def user_items(self, user):
        return [i for i, it in self.items.items() if it["owner"].lower() == user["username"].lower()]

    def groups_owned(self, user):
        return self.owned.get(user["username"], [])

    def delete_group(self, gid):
        self.log.append(("delete group", gid))
        return True

    def set_access(self, item, access):
        self.items[item["id"]]["access"] = access
        self.log.append(("share", item["id"], access))

    def disable_user(self, user):
        self.users[user["username"]]["disabled"] = True
        self.log.append(("disable", user["username"]))
        return True

    def enable_user(self, user):
        self.users[user["username"]]["disabled"] = False
        self.log.append(("enable", user["username"]))
        return True

    def delete_user(self, user):
        self.log.append(("delete user", user["username"]))
        self.users.pop(user["username"])
        return True


def item(owner, access="private", protected=False, groups=()):
    return {"owner": owner, "title": "t", "type": "Feature Service", "access": access, "protected": protected, "groups": list(groups)}


def user(name, email, last=OLD):
    ms = int(datetime.datetime.fromisoformat(last).timestamp() * 1000) if last else -1
    return {"username": name, "email": email, "idp": "", "last_login": ms, "created": int(datetime.datetime(2015, 1, 1).timestamp() * 1000)}


def recheck_with(passed, complete, groups=None):
    def recheck(owners, ledger_db, items=None):
        c = duckdb.connect(ledger_db)
        c.execute("CREATE TABLE IF NOT EXISTS LIFEBOAT_Check (run_id VARCHAR, item_id VARCHAR, passed BOOLEAN, evidence_sha256 VARCHAR)")
        c.execute("CREATE TABLE IF NOT EXISTS LIFEBOAT_AccountCheck (run_id VARCHAR, account VARCHAR, complete BOOLEAN, evidence_sha256 VARCHAR, verified_at TIMESTAMP)")
        c.execute("CREATE TABLE IF NOT EXISTS LIFEBOAT_GroupCheck (run_id VARCHAR, group_id VARCHAR, in_lifeboat BOOLEAN, evidence_sha256 VARCHAR)")
        for i, p in passed.items():
            c.execute("INSERT INTO LIFEBOAT_Check VALUES ('lb1', ?, ?, 'sha-i')", [i, p])
        for a, ok in complete.items():
            c.execute("INSERT INTO LIFEBOAT_AccountCheck VALUES ('lb1', ?, ?, 'sha-a', ?)", [a, ok, NOW])
        for g, ok in (groups or {}).items():
            c.execute("INSERT INTO LIFEBOAT_GroupCheck VALUES ('lb1', ?, ?, 'sha-g')", [g, ok])
        c.close()
        return "lb1"
    return recheck


def new_set(tmp, ledger, name, header, lines, operation="delete"):
    path = os.path.join(tmp, name)
    with open(path, "w", encoding="utf-8") as f:
        f.write("# PROPOSED test\n" + header + "\n" + "\n".join(lines) + "\n")

    class A:
        pass
    a = A()
    a.operation = operation
    a.db, a.csv, a.reason_code, a.reason, a.approved_by, a.approved_on, a.approval_quote = ledger, path, "test-delete", "test", "t", "2026-12-08", "q"
    sid = delete_ledger.new_set(a)
    # today's dry run, as the run requires (written directly: the test's "today" is not the machine's)
    c = delete_ledger.connect(ledger)
    delete_live.ensure_columns(c)
    c.execute(f"INSERT INTO DELETE_Action ({', '.join(delete_live.ACTION_COLUMNS)}) VALUES ({', '.join('?' * len(delete_live.ACTION_COLUMNS))})",
              [sid, "dry", "dry-run", "item", "x", "", "", "", 0, 0, "", "would delete", "not run (dry run)", "", NOW, "", None, None])
    c.close()
    return sid, path


def results(out):
    return {(o["target_id"], o["phase"]): (o["result"], o.get("path"), o["message"]) for o in out}


def main():
    tmp = tempfile.mkdtemp()
    os.environ["AGOL_REPORTS_DIR"] = tmp   # run logs (delete_ledger.main) go here, never into the real reports folder
    os.environ["AGOL_CONFIG_DIR"] = tmp    # no private lists (current groups, owners, protected) from this machine
    os.environ["ORG_EMAIL_DOMAIN"] = "tamu.edu"
    delete_live.ENTRA_LOOKUP = fake_entra
    serve, ledger = os.path.join(tmp, "serve.duckdb"), os.path.join(tmp, "ledger.duckdb")
    serve_db(serve)
    facts = delete_live.Facts(serve)
    no_protected = lambda: {}  # noqa: E731

    # the path rule
    assert delete_live.unreachable("gone_tamu", facts, TODAY) == (True, [])
    for who, why in [("gone_gmail", "an address outside TAMU"), ("gone_sup", "a supervisor is on record"),
                     ("recent_tamu", "signed in or created within 3 years"), ("nca_tamu", "in Entra (no current affiliation)")]:
        ok, w = delete_live.unreachable(who, facts, TODAY)
        assert not ok and why in w, (who, w)
    assert delete_live.unreachable("empty_tamu", facts, TODAY)[0], "never signed in, created long ago"
    assert delete_live.current_dependents(["used1"], {}, facts) == ["used1 is used by bossmap, owned by a current member"]
    assert "current member" in delete_live.current_dependents(["x"], {"x": ["g_cur"]}, facts)[0]

    # refusals
    sid, path = new_set(tmp, ledger, "items.csv", "item_id,owner,lifeboat_backup", ["a1,gone_tamu,confirmed"])
    for kw, msg in [({"confirm": "wrong"}, "--confirm"), ({"confirm": sid, "now": NOW + datetime.timedelta(days=1)}, "no dry run")]:
        try:
            delete_live.run(sid, path, ledger, serve, agol=Fake({}, {}), recheck=recheck_with({}, {}), protected=no_protected,
                            out_dir=tmp, **{"now": NOW, **kw})
            raise AssertionError("not refused")
        except SystemExit as e:
            assert msg in str(e), e

    # an items set: unreachable owner deleted now; gmail owner made private; nca with notice over made private;
    # protected item skipped; failed recheck skipped; dependency keeps an unreachable owner on the normal path
    items = {"a1": item("gone_tamu", "org"), "b1": item("gone_gmail", "public"), "c1": item("nca_tamu", "org"),
             "d1": item("gone_tamu", protected=True), "e1": item("gone_tamu"), "used1": item("used_tamu", "org"),
             "f1": item("flagged_tamu", "org"), "p1": item("prot_tamu")}
    users = {n: user(n, e) for n, e in [("gone_tamu", "gone@tamu.edu"), ("gone_gmail", "gone@gmail.com"), ("nca_tamu", "nca@tamu.edu"),  # made-up addresses: leak-check: allow
                                         ("used_tamu", "used@email.tamu.edu"), ("flagged_tamu", "flag@tamu.edu"), ("prot_tamu", "prot@tamu.edu")]}  # made-up addresses: leak-check: allow
    fake = Fake(items, users)
    sid, path = new_set(tmp, ledger, "items2.csv", "item_id,owner,lifeboat_backup",
                        [f"{i},{it['owner']},confirmed" for i, it in items.items()])
    out = delete_live.run(sid, path, ledger, serve, sid, agol=fake, now=NOW, protected=lambda: {"prot_tamu": {}}, out_dir=tmp,
                          recheck=recheck_with({i: i != "e1" for i in items}, {u: True for u in users}))
    r = results(out)
    assert r[("a1", "live")][:2] == ("deleted", "unreachable"), r[("a1", "live")]
    assert r[("b1", "deprecate")][0] == "made private" and fake.items["b1"]["access"] == "private"
    assert r[("c1", "deprecate")][0] == "made private"
    assert r[("d1", "live")][0] == "skipped" and "protection" in r[("d1", "live")][2]
    assert r[("e1", "live")][0] == "skipped" and "recheck" in r[("e1", "live")][2]
    assert r[("used1", "deprecate")][:2] == ("made private", "normal") and "current depends" in r[("used1", "deprecate")][2]
    assert r[("f1", "live")][0] == "skipped" and "30-day notice" in r[("f1", "live")][2]
    assert r[("p1", "live")][0] == "skipped" and "protected" in r[("p1", "live")][2]
    assert ("delete", "b1") not in fake.log

    # the same set three days later: still waiting; eight days later: deleted, unless shared again
    def again(days, rechecked=None):
        c = delete_ledger.connect(ledger)
        c.execute("INSERT INTO DELETE_Action (set_id, run_id, phase, acted_at) VALUES (?, 'dry', 'dry-run', ?)", [sid, NOW + datetime.timedelta(days=days)])
        c.close()
        return results(delete_live.run(sid, path, ledger, serve, sid, agol=fake, now=NOW + datetime.timedelta(days=days), out_dir=tmp,
                                       protected=lambda: {"prot_tamu": {}},
                                       recheck=recheck_with(rechecked or {i: True for i in items}, {u: True for u in users})))
    serve_today = lambda d: duckdb.connect(serve).execute("UPDATE _meta SET value = ?", [f"x at {d} 06:00"]).close()  # noqa: E731
    serve_today(TODAY + datetime.timedelta(days=3))
    r = again(3)
    assert r[("b1", "live")][0] == "waiting", r[("b1", "live")]
    fake.items["c1"]["access"] = "org"
    serve_today(TODAY + datetime.timedelta(days=8))
    r = again(8)
    assert r[("b1", "live")][0] == "deleted", r[("b1", "live")]
    assert r[("c1", "live")][0] == "skipped" and "shared again" in r[("c1", "live")][2]
    assert r[("a1", "live")][0] == "gone"

    # an accounts set: empty unreachable account deleted; an account owning a group not in the Lifeboat kept;
    # cap respected
    serve_today(TODAY)
    fake2 = Fake({"z1": item("gone_tamu")}, {"empty_tamu": user("empty_tamu", "empty@tamu.edu", None), "gone_tamu": user("gone_tamu", "gone@tamu.edu")},  # made-up addresses: leak-check: allow
                 groups_owned={"gone_tamu": ["g_own"]})
    sid, path = new_set(tmp, ledger, "accounts.csv", "key,user", ["empty_tamu,empty_tamu", "gone_tamu,gone_tamu"])
    r = results(delete_live.run(sid, path, ledger, serve, sid, agol=fake2, now=NOW, protected=no_protected, out_dir=tmp,
                                recheck=recheck_with({"z1": True}, {"empty_tamu": True, "gone_tamu": True}, {"g_own": False})))
    assert r[("empty_tamu", "live")][0] == "deleted", r
    assert r[("z1", "live")][0] == "deleted"
    assert r[("gone_tamu", "live")][0] == "skipped" and "not confirmed in the Lifeboat" in r[("gone_tamu", "live")][2]

    fake3 = Fake({f"m{i}": item("gone_tamu") for i in range(5)}, {"gone_tamu": user("gone_tamu", "gone@tamu.edu")})  # made-up addresses: leak-check: allow
    sid, path = new_set(tmp, ledger, "cap.csv", "item_id,owner,lifeboat_backup", [f"m{i},gone_tamu,confirmed" for i in range(5)])
    out = delete_live.run(sid, path, ledger, serve, sid, agol=fake3, now=NOW, protected=no_protected, out_dir=tmp, cap=2,
                          recheck=recheck_with({f"m{i}": True for i in range(5)}, {"gone_tamu": True}))
    assert [o["result"] for o in out].count("deleted") == 2 and [o["result"] for o in out].count("not reached") == 3

    # D-0196 (14 December 2026): per item, not the whole account. With the account check not complete, a confirmed item
    # still goes; an unconfirmed one stays, and so does a confirmed item it uses; an empty account is not removed
    fake5 = Fake({"pv_src": item("gone_tamu"), "pv_view": item("gone_tamu"), "pv_solo": item("gone_tamu")},
                 {"gone_tamu": user("gone_tamu", "gone@tamu.edu")})  # made-up addresses: leak-check: allow
    sid, path = new_set(tmp, ledger, "peritem.csv", "item_id,owner,lifeboat_backup",
                        ["pv_src,gone_tamu,confirmed", "pv_view,gone_tamu,confirmed", "pv_solo,gone_tamu,confirmed"])
    r = results(delete_live.run(sid, path, ledger, serve, sid, agol=fake5, now=NOW, protected=no_protected, out_dir=tmp,
                                recheck=recheck_with({"pv_src": True, "pv_view": False, "pv_solo": True}, {"gone_tamu": False})))
    assert r[("pv_solo", "live")][:2] == ("deleted", "unreachable"), r[("pv_solo", "live")]
    assert r[("pv_view", "live")][0] == "skipped" and "recheck" in r[("pv_view", "live")][2]
    assert r[("pv_src", "live")][0] == "skipped" and "stays: pv_view" in r[("pv_src", "live")][2], r[("pv_src", "live")]
    fake6 = Fake({}, {"empty_tamu": user("empty_tamu", "empty@tamu.edu", None)})  # made-up addresses: leak-check: allow
    sid, path = new_set(tmp, ledger, "acct_incomplete.csv", "key,user", ["empty_tamu,empty_tamu"])
    r = results(delete_live.run(sid, path, ledger, serve, sid, agol=fake6, now=NOW, protected=no_protected, out_dir=tmp,
                                recheck=recheck_with({}, {"empty_tamu": False})))
    assert r[("empty_tamu", "live")][0] == "skipped" and "account check not complete" in r[("empty_tamu", "live")][2], r

    # the Entra recheck (kubernetes-config#345, D-0206): an old site lookup no longer refuses the run; a recheck that
    # cannot be made, or leaves an owner unchecked, does; each result is stored in DELETE_EntraRecheck
    serve_today(TODAY - datetime.timedelta(days=10))
    for setting, msg in [({"fail": True}, "could not be made"), ({"throttle": ["empty_tamu"]}, "did not complete")]:
        ENTRA.clear()
        ENTRA.update(setting)
        before = len(fake3.log)
        try:
            delete_live.run(sid, path, ledger, serve, sid, agol=fake3, now=NOW, protected=no_protected, out_dir=tmp, recheck=recheck_with({}, {}))
            raise AssertionError("not refused")
        except SystemExit as e:
            assert msg in str(e) and "Nothing was changed" in str(e), e
        assert len(fake3.log) == before, "nothing changed in ArcGIS Online"
    ENTRA.clear()
    serve_today(TODAY)
    # make-private and disable (kubernetes-config#239): reversible, recorded with the state before, and undone
    serve_today(TODAY)
    fake4 = Fake({"q1": item("gone_tamu", "public", groups=["g1"]), "q2": item("gone_tamu", "org"), "q3": item("gone_tamu", "private"),
                  "q4": item("boss", "public")},
                 {"gone_tamu": dict(user("gone_tamu", "gone@tamu.edu"), disabled=False), "boss": user("boss", "boss@tamu.edu")})  # made-up addresses: leak-check: allow
    sid, path = new_set(tmp, ledger, "priv.csv", "key,user", ["gone_tamu,gone_tamu", "boss,boss"], operation="make-private")
    r = results(delete_live.run_op(sid, path, ledger, serve, sid, "make-private", agol=fake4, now=NOW, protected=no_protected, out_dir=tmp))
    assert r[("q1", "live")][0] == "made private" and fake4.items["q1"]["access"] == "private" and fake4.items["q1"]["groups"] == ["g1"]
    assert r[("q2", "live")][0] == "made private" and r[("q3", "live")][0] == "unchanged"
    assert r[("boss", "live")][0] == "skipped" and "current" in r[("boss", "live")][2] and fake4.items["q4"]["access"] == "public"
    try:   # the wrong command for the set
        delete_live.run(sid, path, ledger, serve, sid, agol=fake4, now=NOW, protected=no_protected, out_dir=tmp, recheck=recheck_with({}, {}))
        raise AssertionError("not refused")
    except SystemExit as e:
        assert "make-private" in str(e)
    c = delete_ledger.connect(ledger)
    run_id = c.execute("SELECT run_id FROM DELETE_Action WHERE set_id = ? AND phase = 'live' LIMIT 1", [sid]).fetchone()[0]
    assert json.loads(c.execute("SELECT before_state FROM DELETE_Action WHERE target_id = 'q1' AND run_id = ?", [run_id]).fetchone()[0]) == {"access": "public", "groups": ["g1"]}
    c.close()
    fake4.items["q2"]["access"] = "org"   # shared again by someone since: the undo leaves it
    r = results(delete_live.undo(sid, run_id, ledger, sid, agol=fake4, now=NOW, out_dir=tmp))
    assert r[("q1", "undo")][0] == "shared again" and fake4.items["q1"]["access"] == "public"
    assert r[("q2", "undo")][0] == "skipped"
    r = results(delete_live.undo(sid, run_id, ledger, sid, agol=fake4, now=NOW, out_dir=tmp))
    assert r[("q1", "undo")][2].endswith("undone already")

    fake4.items["q1"]["access"] = "public"
    sid, path = new_set(tmp, ledger, "dis.csv", "key,user", ["gone_tamu,gone_tamu"], operation="disable")
    out = delete_live.run_op(sid, path, ledger, serve, sid, "disable", agol=fake4, now=NOW, protected=no_protected, out_dir=tmp)
    r = results(out)
    assert r[("gone_tamu", "live")][0] == "disabled" and fake4.users["gone_tamu"]["disabled"]
    assert r[("q1", "live")][0] == "made private", "4A: disabling makes the content private too"
    r = results(delete_live.undo(sid, out[0]["run_id"], ledger, sid, agol=fake4, now=NOW, out_dir=tmp))
    assert r[("gone_tamu", "undo")][0] == "enabled" and r[("q1", "undo")][0] == "shared again" and not fake4.users["gone_tamu"]["disabled"]
    try:
        new_set(tmp, ledger, "dis-items.csv", "item_id,owner,lifeboat_backup", ["q1,gone_tamu,confirmed"], operation="disable")
        raise AssertionError("not refused")
    except SystemExit as e:
        assert "lists accounts" in str(e)
    # make-private at scale (kubernetes-config#239, 2A): only items the item report shows shared, batches that carry on
    # where the last stopped, and undo of every run of the set
    c = duckdb.connect(serve)
    c.execute('CREATE TABLE OrganizationItems_2026_12_07 ("Owner" VARCHAR, "Item ID" VARCHAR, "Share Level" VARCHAR, "In Recycle Bin" VARCHAR)')
    c.execute("INSERT INTO OrganizationItems_2026_12_07 VALUES ('gone_tamu', 's1', 'public', 'No'), ('gone_tamu', 's2', 'org', 'No'), "
              "('gone_tamu', 's4', 'private', 'No'), ('empty_tamu', 'e1', 'public', 'No'), ('empty_tamu', 'e2', 'public', 'Yes')")
    c.close()
    fake6 = Fake({"s1": item("gone_tamu", "public", groups=["g1"]), "s2": item("gone_tamu", "org"), "s3": item("gone_tamu", "public"),
                  "s4": item("gone_tamu", "private"), "e1": item("empty_tamu", "public")},
                 {"gone_tamu": user("gone_tamu", "gone@tamu.edu"), "empty_tamu": user("empty_tamu", "empty@tamu.edu"),  # made-up addresses: leak-check: allow
                  "gone_gmail": user("gone_gmail", "gone@gmail.com")})  # made-up addresses: leak-check: allow
    sid, path = new_set(tmp, ledger, "big.csv", "key,user", ["gone_tamu,gone_tamu", "empty_tamu,empty_tamu", "gone_gmail,gone_gmail"],
                        operation="make-private")
    r = results(delete_live.run_op(sid, path, ledger, serve, sid, "make-private", agol=fake6, now=NOW, protected=no_protected, out_dir=tmp, cap=2))
    assert r[("s1", "live")][0] == "made private" and r[("s2", "live")][0] == "made private"
    assert ("e1", "live") not in r and fake6.items["e1"]["access"] == "public", "stopped at the cap"
    assert ("s3", "live") not in r and ("s4", "live") not in r, "only items the report shows shared are read"
    fake6.log.clear()
    r = results(delete_live.run_op(sid, path, ledger, serve, sid, "make-private", agol=fake6, now=NOW + datetime.timedelta(minutes=1),
                                   protected=no_protected, out_dir=tmp, cap=2))
    assert ("s1", "live") not in r and ("s2", "live") not in r and fake6.log == [("private", "e1")], "done items are skipped, not read"
    assert r[("gone_gmail", "live")][0] == "unchanged" and "nothing shared" in r[("gone_gmail", "live")][2]
    r = results(delete_live.run_op(sid, path, ledger, serve, sid, "make-private", agol=fake6, now=NOW + datetime.timedelta(minutes=2),
                                   protected=no_protected, out_dir=tmp, read_all=True))
    assert r[("s3", "live")][0] == "made private" and r[("s4", "live")][0] == "unchanged" and ("s1", "live") not in r
    real = (delete_live.ArcGIS, delete_live.db.agol_gis)
    delete_live.ArcGIS, delete_live.db.agol_gis = (lambda gis: fake6), (lambda **k: None)
    try:
        delete_ledger.main(["--db", ledger, "undo", "--set", sid, "--all-runs", "--confirm", sid])
    finally:
        delete_live.ArcGIS, delete_live.db.agol_gis = real
    assert [fake6.items[i]["access"] for i in ("s1", "s2", "s3", "s4", "e1")] == ["public", "org", "public", "private", "public"]
    assert fake6.items["s1"]["groups"] == ["g1"]
    fake6.log.clear()
    delete_live.run_op(sid, path, ledger, serve, sid, "make-private", agol=fake6, now=NOW + datetime.timedelta(minutes=5),
                       protected=no_protected, out_dir=tmp)
    assert sorted(x[1] for x in fake6.log) == ["e1", "s1", "s2"], "after an undo, the set can be run again"
    # overrides (kubernetes-config#241, 1A 2A): a current owner's item deleted at once only with all three; a failed
    # recheck never; each override recorded on the row
    serve_today(TODAY)
    fake5 = Fake({"own1": item("boss", "public"), "own2": item("boss", "private")}, {"boss": user("boss", "boss@tamu.edu", "2026-12-01")})  # made-up addresses: leak-check: allow
    sid, path = new_set(tmp, ledger, "own.csv", "item_id,owner,lifeboat_backup", ["own1,boss,confirmed", "own2,boss,confirmed"])
    rc = recheck_with({"own1": True, "own2": False}, {})
    r = results(delete_live.run(sid, path, ledger, serve, sid, agol=fake5, now=NOW, protected=no_protected, out_dir=tmp, recheck=rc))
    assert r[("own1", "live")][0] == "skipped" and "owner is current" in r[("own1", "live")][2]
    r = results(delete_live.run(sid, path, ledger, serve, sid, agol=fake5, now=NOW, protected=no_protected, out_dir=tmp, recheck=rc,
                                overrides=["current-owner"]))
    assert r[("own1", "live")][0] == "skipped" and "30-day notice" in r[("own1", "live")][2]
    r = results(delete_live.run(sid, path, ledger, serve, sid, agol=fake5, now=NOW, protected=no_protected, out_dir=tmp, recheck=rc,
                                overrides=["current-owner", "notice"]))
    assert r[("own1", "deprecate")][0] == "made private", r
    fake5.items["own1"]["access"] = "public"
    r = results(delete_live.run(sid, path, ledger, serve, sid, agol=fake5, now=NOW, protected=no_protected, out_dir=tmp, recheck=rc,
                                overrides=["current-owner", "notice", "week"]))
    assert r[("own1", "live")][0] == "deleted" and "OVERRIDDEN: current-owner, notice, week" in r[("own1", "live")][2], r[("own1", "live")]
    assert r[("own2", "live")][0] == "skipped" and "recheck" in r[("own2", "live")][2]
    for bad in (["backup"], ["recheck"]):
        try:
            delete_live.run(sid, path, ledger, serve, sid, agol=fake5, now=NOW, protected=no_protected, out_dir=tmp, recheck=rc, overrides=bad)
            raise AssertionError("not refused")
        except SystemExit as e:
            assert "cannot override" in str(e)
    # restore (kubernetes-config#241, 3B): only items this ledger deleted; copied back, shared as before, checked
    import types
    import delete_restore
    c = duckdb.connect(ledger)
    c.execute("CREATE TABLE IF NOT EXISTS LIFEBOAT_Check (run_id VARCHAR, item_id VARCHAR, passed BOOLEAN, evidence_sha256 VARCHAR)")
    for col in ("item_owner", "access", "group_ids", "lifeboat_item_id", "title", "item_type"):
        c.execute(f"ALTER TABLE LIFEBOAT_Check ADD COLUMN IF NOT EXISTS {col} VARCHAR")
    c.execute("ALTER TABLE LIFEBOAT_Check ADD COLUMN IF NOT EXISTS checked_at TIMESTAMP")
    c.execute("INSERT INTO LIFEBOAT_Check (run_id, item_id, passed, item_owner, access, group_ids, lifeboat_item_id, title, item_type, checked_at) "
              "VALUES ('lbx', 'own1', true, 'boss', 'public', '[\"g1\", \"gone\"]', 'own1', 'Roads', 'Feature Service', ?)", [NOW])
    c.close()
    layer = {"name": "roads", "geometry": "esriGeometryPolyline", "fields": [["name", "esriFieldTypeString"]], "features": 10,
             "sample": [[{"name": "a"}, "[1.0, 2.0]"]]}

    class P:
        def __init__(self, features=10, held_by=None, owner_exists=True):
            self.features, self.shared, self.held_by, self.owner_exists, self.placed = features, None, held_by, owner_exists, None
        def me(self): return "admin_tamu"
        def user_exists(self, name): return self.owner_exists
        def where(self, item): return self.held_by or self.placed
        def in_agol(self, iid): return False
        def lifeboat_item(self, iid): return types.SimpleNamespace(id=iid, type="Feature Service", which="lb")
        def clone(self, lb, owner, folder=None):
            self.placed = (owner, folder or "")
            return types.SimpleNamespace(id="new1", type="Feature Service", which="agol"), ["new1"]
        def share(self, item, access, gids):
            self.shared = (access, gids)
            return [g for g in gids if g != "gone"], [g for g in gids if g == "gone"]
        def facts(self, item):
            return {"type": "Feature Service", "layers": [["layer", dict(layer, features=self.features if item.which == "agol" else 10,
                                                                          fields=layer["fields"] + ([["globalid", "x"]] if item.which == "lb" else []))]]}
        def item_url(self, portal, iid): return f"https://{portal}/home/item.html?id={iid}"

    sid_own = c_sid = duckdb.connect(ledger).execute("SELECT set_id FROM DELETE_Action WHERE target_id = 'own1' AND result = 'deleted'").fetchone()[0]
    r = results(delete_restore.restore(sid_own, "own1", ledger, sid_own, portals=P(features=9), now=NOW, out_dir=tmp))
    assert r[("own1", "restore-check")][:1] == ("failed",) and "counts" in r[("own1", "restore-check")][2]
    # the copy left with the administrator who ran it (7 December 2026): the restore-check fails on its owner
    r = results(delete_restore.restore(sid_own, "own1", ledger, sid_own, portals=P(held_by=("admin_tamu", "")), now=NOW, out_dir=tmp))
    assert r[("own1", "restore-check")][0] == "failed" and "owner" in r[("own1", "restore-check")][2], r
    # --to (Dan, 7 December 2026): an owner whose account is gone gets it in the runner's folder named for them
    p_gone = P(owner_exists=False)
    r = results(delete_restore.restore(sid_own, "own1", ledger, sid_own, portals=p_gone, now=NOW, out_dir=tmp))
    assert p_gone.placed == ("admin_tamu", "boss") and "admin_tamu's folder boss" in r[("own1", "restore")][2], r
    assert r[("own1", "restore-check")][0] == "passed", r
    c = duckdb.connect(ledger)
    c.execute("DELETE FROM DELETE_Restore WHERE passed")   # so the restores below are not refused as done already
    c.close()
    # --to user:<account> (a supervisor who wants it): that account, a folder named for the owner
    p_sup = P()
    r = results(delete_restore.restore(sid_own, "own1", ledger, sid_own, portals=p_sup, now=NOW, out_dir=tmp, to="user:chief_tamu"))
    assert p_sup.placed == ("chief_tamu", "boss") and r[("own1", "restore-check")][0] == "passed", r
    c = duckdb.connect(ledger)
    c.execute("DELETE FROM DELETE_Restore WHERE passed")
    c.close()
    for bad in ("onwer", "user:"):
        try:
            delete_restore.restore(sid_own, "own1", ledger, sid_own, portals=P(), now=NOW, out_dir=tmp, to=bad)
            raise AssertionError("not refused")
        except SystemExit as e:
            assert "--to is one of" in str(e), e
    try:
        delete_restore.restore(sid_own, "own1", ledger, sid_own, portals=P(owner_exists=False), now=NOW, out_dir=tmp, to="owner")
        raise AssertionError("not refused")
    except SystemExit as e:
        assert "no longer has an account" in str(e), e
    p_ = P()
    r = results(delete_restore.restore(sid_own, "own1", ledger, sid_own, portals=p_, now=NOW, out_dir=tmp))
    assert r[("own1", "restore")][0] == "restored" and "new1" in r[("own1", "restore")][2] and "1 group(s) no longer exist" in r[("own1", "restore")][2]
    assert r[("own1", "restore-check")][0] == "passed", r
    assert p_.shared == ("public", ["g1", "gone"])
    c = duckdb.connect(ledger)
    assert c.execute("SELECT COUNT(*), COUNT(*) FILTER (WHERE passed) FROM DELETE_Restore").fetchone() == (3, 1)
    c.close()
    for iid, msg in [("own2", "has not deleted"), ("q1", "has not deleted"), ("own1", "restored already")]:
        try:
            delete_restore.restore(sid_own, iid, ledger, sid_own, portals=P(), now=NOW, out_dir=tmp)
            raise AssertionError("not refused")
        except SystemExit as e:
            assert msg in str(e), e
    # --all leaves out a deleted account (an account set records it with result deleted): only items are restored
    c = duckdb.connect(ledger)
    c.execute("INSERT INTO DELETE_Action BY NAME SELECT ? AS set_id, 'acct-run' AS run_id, 'live' AS phase, 'account' AS target_kind, "
              "'boss' AS target_id, 'boss' AS owner, 'delete' AS action, 'deleted' AS result, ? AS acted_at", [sid_own, NOW])
    assert delete_restore.deleted_items(c, sid_own) == [], delete_restore.deleted_items(c, sid_own)
    c.close()
    # --all (Dan, 7 December 2026): the whole set; own1 is restored already, so nothing is left
    try:
        delete_restore.restore_set(sid_own, ledger, sid_own, portals=P(), now=NOW, out_dir=tmp)
        raise AssertionError("not refused")
    except SystemExit as e:
        assert "no deleted item left" in str(e), e
    c = duckdb.connect(ledger)
    c.execute("DELETE FROM DELETE_Restore WHERE passed")
    c.close()
    out = delete_restore.restore_set(sid_own, ledger, sid_own, portals=P(owner_exists=False), now=NOW, out_dir=tmp, to="owner")
    assert out == {"own1": "REFUSED: boss no longer has an account; use --to me or --to user:<account>. Nothing was changed."}, out
    out = delete_restore.restore_set(sid_own, ledger, sid_own, portals=P(), now=NOW, out_dir=tmp, to="user:chief_tamu")
    assert out == {"own1": "restored"}, out
    # --again (1A): refused while the restored copy is in ArcGIS Online, allowed once it has been deleted
    class P2(P):
        def __init__(self, copy_there, **k):
            super().__init__(**k); self.copy_there = copy_there
        def in_agol(self, iid): return self.copy_there and iid == "new1"
    try:
        delete_restore.restore(sid_own, "own1", ledger, sid_own, portals=P2(False), now=NOW, out_dir=tmp)
        raise AssertionError("not refused")
    except SystemExit as e:
        assert "--again" in str(e), e
    try:
        delete_restore.restore(sid_own, "own1", ledger, sid_own, portals=P2(True), now=NOW, out_dir=tmp, again=True)
        raise AssertionError("not refused")
    except SystemExit as e:
        assert "still in ArcGIS Online" in str(e), e
    r = results(delete_restore.restore(sid_own, "own1", ledger, sid_own, portals=P2(False), now=NOW, out_dir=tmp, again=True))
    assert r[("own1", "restore-check")][0] == "passed", r
    entra_recheck(tmp, serve, no_protected)
    print("delete_live: all tests passed")


def entra_recheck(tmp, serve, no_protected):
    """The run decides by its own Entra recheck, not the site's lookup (kubernetes-config#345, D-0206)."""
    ledger = os.path.join(tmp, "ledger-recheck.duckdb")
    # the site says all four are not in Entra and long gone; Entra now says otherwise for three of them
    ENTRA.clear()
    ENTRA.update({"gone_tamu": {"found": False},                                   # still not in Entra: unreachable
                  "empty_tamu": {"found": True, "groups": ["g-current"]},          # back: current
                  "recent_tamu": {"found": True, "groups": ["g-affil"]},           # affiliate only: held
                  "prot_tamu": {"found": False, "manager": "boss@tamu.edu"}})      # made-up addresses: leak-check: allow
    items = {"r1": item("gone_tamu"), "r2": item("empty_tamu"), "r3": item("recent_tamu"), "r4": item("prot_tamu")}
    users = {n: user(n, f"{n}@tamu.edu") for n in ("gone_tamu", "empty_tamu", "recent_tamu", "prot_tamu")}  # made-up addresses: leak-check: allow
    fake = Fake(items, users)
    sid, path = new_set(tmp, ledger, "recheck.csv", "item_id,owner,lifeboat_backup", [f"{i},{it['owner']},confirmed" for i, it in items.items()])

    # the dry run rechecks and reports it
    class A:
        pass
    a = A()
    a.db, a.set, a.csv, a.serve = ledger, sid, path, serve
    ENTRA_CALLS.clear()
    works, delete_ledger.works_picture = delete_ledger.works_picture, lambda *_: (lambda _: "")   # it reads ArcGIS Online
    try:
        delete_ledger.dry_run(a)
    finally:
        delete_ledger.works_picture = works
    assert ENTRA_CALLS == [sorted(users)], ENTRA_CALLS
    c = delete_ledger.connect(ledger)
    dry = {t: (act, why) for t, act, why in c.execute("SELECT target_id, action, message FROM DELETE_Action WHERE set_id = ? AND phase = 'dry-run' "
                                                     "AND run_id <> 'dry'", [sid]).fetchall()}
    c.close()
    assert dry["r1"][0] == "would delete" and "unreachable owner" in dry["r1"][1] and "Entra rechecked" in dry["r1"][1], dry["r1"]
    assert dry["r2"][0] == "would skip" and "current on this run's Entra recheck" in dry["r2"][1], dry["r2"]
    assert dry["r3"][0] == "would skip" and "affiliate only" in dry["r3"][1], dry["r3"]

    # the live run rechecks again, itself, and decides by it
    ENTRA_CALLS.clear()
    out = delete_live.run(sid, path, ledger, serve, sid, agol=fake, now=NOW, protected=no_protected, out_dir=tmp,
                          recheck=recheck_with({i: True for i in items}, {u: True for u in users}))
    assert ENTRA_CALLS == [sorted(users)], ENTRA_CALLS
    r = results(out)
    assert r[("r1", "live")][:2] == ("deleted", "unreachable") and "Entra rechecked" in r[("r1", "live")][2], r[("r1", "live")]
    assert r[("r2", "live")][0] == "skipped" and "current on this run's Entra recheck" in r[("r2", "live")][2], r[("r2", "live")]
    assert r[("r3", "live")][0] == "skipped" and "affiliate only" in r[("r3", "live")][2], r[("r3", "live")]
    assert ("r4", "live") not in r or r[("r4", "live")][1] != "unreachable", "a supervisor in Entra now: not unreachable"
    assert ("delete", "r2") not in fake.log and ("delete", "r3") not in fake.log

    # stored, append-only, one row per owner per run, with the site's classification beside the new one
    c = delete_ledger.connect(ledger)
    rows = c.execute("SELECT phase, owner, found, classification, site_classification, hold_reason, supervisor_email "
                     "FROM DELETE_EntraRecheck WHERE set_id = ? ORDER BY phase, owner", [sid]).fetchall()
    c.close()
    assert [x[0] for x in rows] == ["dry-run"] * 4 + ["live"] * 4, rows
    live = {x[1]: x for x in rows[4:]}
    assert live["empty_tamu"][2:5] == (True, "current", "not in Entra"), live["empty_tamu"]
    assert live["recent_tamu"][3] == "no current affiliation" and "affiliate only" in live["recent_tamu"][5], live["recent_tamu"]
    assert live["gone_tamu"][2:4] == (False, "not in Entra") and live["gone_tamu"][5] is None
    assert live["prot_tamu"][6] == "boss@tamu.edu"  # made-up addresses: leak-check: allow
    # a supervisor in Entra now takes the owner off the unreachable path; the site's own facts are left as they were
    site = delete_live.Facts(serve)
    f, _ = delete_live.recheck_owners(["prot_tamu", "empty_tamu"], site, ledger, sid, "t", "test", NOW)
    assert "a supervisor is on record" in delete_live.unreachable("prot_tamu", f, TODAY)[1]
    assert f.current("empty_tamu") and not site.current("empty_tamu") and not site.rechecked
    ENTRA.clear()


if __name__ == "__main__":
    main()
