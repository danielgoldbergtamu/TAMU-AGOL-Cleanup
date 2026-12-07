"""Tests of the live delete step (tools/delete_live.py) against a fake ArcGIS Online and made-up data. Nothing here
signs in anywhere. Run: .venv-web/Scripts/python.exe tests/test_delete_live.py"""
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

NOW = datetime.datetime(2026, 12, 8, 9, 0)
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
    c.execute("CREATE TABLE HIST_Supervisors (UserEmail VARCHAR, ManagerEmail VARCHAR)")
    c.execute("INSERT INTO HIST_Supervisors VALUES ('sup@tamu.edu', 'boss@tamu.edu'), ('gone@tamu.edu', '')")  # made-up addresses: leak-check: allow
    c.execute("CREATE TABLE LIFEBOAT_Check (item_id VARCHAR, owner BOOLEAN, item_owner VARCHAR, detail VARCHAR, group_ids VARCHAR, checked_at TIMESTAMP)")
    c.execute("INSERT INTO LIFEBOAT_Check VALUES ('bossmap', true, 'boss', ?, '[]', ?)", [json.dumps({"depends_on": ["used1"]}), NOW])
    c.execute("CREATE TABLE AGOL_Group (group_id VARCHAR, members VARCHAR, read_at TIMESTAMP)")
    c.execute("INSERT INTO AGOL_Group VALUES ('g_cur', ?, ?)", [json.dumps(["boss", "gone_tamu"]), NOW])
    c.execute("CREATE TABLE _meta (key VARCHAR, value VARCHAR)")
    c.execute("INSERT INTO _meta VALUES ('entra_ingested:x', ?)", [f"/data/entra-inbox/x.csv at {TODAY} 06:41"])
    c.close()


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
    def recheck(owners, ledger_db):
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


def new_set(tmp, ledger, name, header, lines):
    path = os.path.join(tmp, name)
    with open(path, "w", encoding="utf-8") as f:
        f.write("# PROPOSED test\n" + header + "\n" + "\n".join(lines) + "\n")

    class A:
        pass
    a = A()
    a.db, a.csv, a.reason_code, a.reason, a.approved_by, a.approved_on, a.approval_quote = ledger, path, "test-delete", "test", "t", "2026-12-08", "q"
    sid = delete_ledger.new_set(a)
    # today's dry run, as the run requires (written directly: the test's "today" is not the machine's)
    c = delete_ledger.connect(ledger)
    delete_live.ensure_columns(c)
    c.execute(f"INSERT INTO DELETE_Action ({', '.join(delete_live.ACTION_COLUMNS)}) VALUES ({', '.join('?' * len(delete_live.ACTION_COLUMNS))})",
              [sid, "dry", "dry-run", "item", "x", "", "", "", 0, 0, "", "would delete", "not run (dry run)", "", NOW, "", None])
    c.close()
    return sid, path


def results(out):
    return {(o["target_id"], o["phase"]): (o["result"], o["path"], o["message"]) for o in out}


def main():
    tmp = tempfile.mkdtemp()
    serve, ledger = os.path.join(tmp, "serve.duckdb"), os.path.join(tmp, "ledger.duckdb")
    serve_db(serve)
    facts = delete_live.Facts(serve)
    no_protected = lambda: {}  # noqa: E731

    # the path rule
    assert delete_live.unreachable("gone_tamu", facts, TODAY, account_complete=True) == (True, [])
    for who, why in [("gone_gmail", "an address outside TAMU"), ("gone_sup", "a supervisor is on record"),
                     ("recent_tamu", "signed in or created within 3 years"), ("nca_tamu", "in Entra (no current affiliation)")]:
        ok, w = delete_live.unreachable(who, facts, TODAY, account_complete=True)
        assert not ok and why in w, (who, w)
    assert delete_live.unreachable("gone_tamu", facts, TODAY, account_complete=False)[1] == ["Lifeboat account check not complete"]
    assert delete_live.unreachable("gone_tamu", facts, TODAY)[1] == ["Lifeboat account not checked"]
    assert delete_live.unreachable("empty_tamu", facts, TODAY, account_complete=True)[0], "never signed in, created long ago"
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
    assert r[("b1", "live")][0] == "deleted"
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

    # stale site database refused
    serve_today(TODAY - datetime.timedelta(days=1))
    try:
        delete_live.run(sid, path, ledger, serve, sid, agol=fake3, now=NOW, protected=no_protected, out_dir=tmp, recheck=recheck_with({}, {}))
        raise AssertionError("not refused")
    except SystemExit as e:
        assert "not today" in str(e)
    print("delete_live: all tests passed")


if __name__ == "__main__":
    main()
