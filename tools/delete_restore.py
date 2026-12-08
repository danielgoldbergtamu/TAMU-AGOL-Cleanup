"""Restores an item this ledger deleted, from the Lifeboat to ArcGIS Online, and checks the result
(kubernetes-config#241; decided 7 December 2026, 3B: this project restores, not GEO Jobe Backup My Org, which the
maintainer is moving away from because it is not reliable).

    delete_ledger.py restore --set <set id> --item <deleted item id> --confirm <set id>

1  Refuses unless the set id is typed again, this ledger deleted that item in a live run, and the item is not back in
   ArcGIS Online already.
2  Reads the item's Lifeboat copy (the read-only Lifeboat account; nothing is written there) and what it was in ArcGIS
   Online (its newest backup check: owner, sharing, groups).
3  Copies it into ArcGIS Online under its original owner (arcgis clone_items, signed in with the maintainer's ArcGIS
   Pro sign-in). The copy gets a new item id, and a hosted layer a new service address: anything that used the old
   ones needs pointing at the new ones, which the restore test is meant to show.
4  Shares it as it was: the same level (private, organization, public) and every group that still exists.
5  The restore-check: compares the restored item with its Lifeboat copy using the backup check's own tests (type,
   layers and tables, fields, geometry, feature and attachment counts, the first features, file size), with the
   evidence sealed by its SHA-256.

Recorded in the ledger: DELETE_Action rows (phase restore, and restore-check with the evidence's hash) and
DELETE_Restore (the evidence itself), and a results CSV. Like everything in the ledger, append-only.
"""
import datetime
import json
import os
import sys

import duckdb

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import agol_db as db  # noqa: E402

RESTORE_SCHEMA = """CREATE TABLE IF NOT EXISTS DELETE_Restore (
    set_id VARCHAR, run_id VARCHAR, item_id VARCHAR, restored_id VARCHAR, restored_url VARCHAR, lifeboat_id VARCHAR,
    lifeboat_url VARCHAR, owner VARCHAR, restored_at TIMESTAMP, passed BOOLEAN, failed_tests VARCHAR, evidence VARCHAR,
    evidence_sha256 VARCHAR)"""


class Portals:
    """The calls a restore makes: the Lifeboat (read-only) and ArcGIS Online (the maintainer's sign-in). The tests use
    a fake with the same methods."""

    def __init__(self, agol, lifeboat):
        self.agol, self.lb = agol, lifeboat

    def in_agol(self, iid):
        return self.agol.content.get(iid) is not None

    def works(self, item):
        """Does the restored item work now (item_works.check, kubernetes-config#258)."""
        import item_works
        return item_works.check(self.agol, item)

    def lifeboat_item(self, iid):
        return self.lb.content.get(iid)

    def clone(self, lb_item, owner):
        new = self.agol.content.clone_items([lb_item], owner=owner, copy_data=True)
        mine = [n for n in new if n.type == lb_item.type] or new
        if not mine:
            raise RuntimeError("clone_items made nothing")
        # clone_items(owner=...) put the copies in the signed-in administrator's own content, not the owner's (7 December
        # 2026, both restore tests): each copy is given to the owner, and the restore-check tests who holds it
        for n in new:
            self.give_to(n, owner)
        return self.agol.content.get(mine[0].id), [n.id for n in new]

    def give_to(self, item, owner):
        """The item, given to owner (root folder) if someone else holds it. Only the restored copies are given."""
        if (item.owner or "").lower() != owner.lower():
            if not item.reassign_to(owner):
                raise RuntimeError(f"could not give {item.id} to {owner}")

    def owner_of(self, item):
        return self.agol.content.get(item.id).owner

    def share(self, item, access, group_ids):
        """(groups shared with, groups that no longer exist)."""
        from arcgis.gis import SharingLevel
        if access in ("org", "public"):
            item.sharing.sharing_level = {"org": SharingLevel.ORG, "public": SharingLevel.EVERYONE}[access]
        done, missing = [], []
        for gid in group_ids:
            g = self.agol.groups.get(gid)
            if g is None:
                missing.append(gid)
                continue
            item.sharing.groups.add(g)
            done.append(gid)
        return done, missing

    def facts(self, item):
        import lifeboat_check
        return lifeboat_check.item_facts(item)

    def item_url(self, portal, iid):
        base = (self.agol if portal == "agol" else self.lb).url.rstrip("/")
        return f"{base}/home/item.html?id={iid}"


def compare_restored(r, l):
    """{test: True/False/None} and details, the restored item (r) against its Lifeboat copy (l), with the backup check's
    rules: fields the Lifeboat adds are left out, the first features compared within the data store's precision."""
    import lifeboat_check as lc
    tests, detail = {}, {}
    tests["type"] = r.get("type") == l.get("type")
    rl, ll = r.get("layers"), l.get("layers")
    if isinstance(ll, list):
        if not isinstance(rl, list) or len(rl) != len(ll):
            tests["structure"] = False
            detail["layers"] = [len(rl) if isinstance(rl, list) else rl, len(ll)]
        else:
            fields = lambda x: sorted(f for f in x.get("fields", []) if f[0] not in lc.SYSTEM_FIELDS)
            tests["structure"] = all(a[0] == b[0] and fields(a[1]) == fields(b[1]) and a[1].get("geometry") == b[1].get("geometry")
                                     for a, b in zip(rl, ll))
            tests["counts"] = all(a[1].get("features") == b[1].get("features") and a[1].get("attachments") == b[1].get("attachments")
                                  for a, b in zip(rl, ll))
            tests["usable"] = all(lc.same_sample(a[1].get("sample"), b[1].get("sample")) for a, b in zip(rl, ll) if "sample" in b[1])
            detail["layers"] = [{"name": b[1].get("name"), "features": [a[1].get("features"), b[1].get("features")],
                                 "fields": [len(fields(a[1])), len(fields(b[1]))]} for a, b in zip(rl, ll)]
    if l.get("type") in lc.FILE_TYPES:
        tests["files"] = r.get("size") == l.get("size")
        detail["size"] = [r.get("size"), l.get("size")]
    return tests, detail


def give_back(set_id, item_id, ledger_db, confirm, portals=None):
    """A copy an earlier restore left in the administrator's content, given to its owner (the 7 December 2026 bug in
    Portals.clone). Only the copies DELETE_Restore records for this set and item. Changes ArcGIS Online: run only on
    the maintainer's go-ahead in chat."""
    import delete_live
    from delete_ledger import connect
    if confirm != set_id:
        delete_live.refuse(f"--confirm must repeat the set id ({set_id}).")
    with connect(ledger_db) as con:
        r = con.execute("SELECT restored_id, owner, title_of FROM (SELECT d.restored_id, d.owner, "
                        "(SELECT a.title FROM DELETE_Action a WHERE a.set_id = d.set_id AND a.target_id = d.item_id LIMIT 1) AS title_of, d.restored_at "
                        "FROM DELETE_Restore d WHERE d.set_id = ? AND d.item_id = ?) ORDER BY restored_at DESC LIMIT 1", [set_id, item_id]).fetchone()
    if not r:
        delete_live.refuse(f"set {set_id} has no restore of {item_id}.")
    new_id, owner, title = r
    if portals is None:
        import lifeboat_check
        portals = Portals(db.agol_gis(personal=True), lifeboat_check.lifeboat_gis())
    item = portals.agol.content.get(new_id)
    if item is None:
        delete_live.refuse(f"the restored copy {new_id} is not in ArcGIS Online.")
    before = item.owner
    portals.give_to(item, owner)
    after = portals.owner_of(item)
    ok = (after or "").lower() == owner.lower()
    now = datetime.datetime.now()
    with connect(ledger_db) as con:
        delete_live.ensure_columns(con)
        con.execute(f"INSERT INTO DELETE_Action ({', '.join(delete_live.ACTION_COLUMNS)}) VALUES ({', '.join('?' * len(delete_live.ACTION_COLUMNS))})",
                    [set_id, f"{now:%Y%m%d-%H%M%S}-give-back", "give-back", "item", item_id, title, owner, None, None, None, None,
                     "give to owner", "given" if ok else "failed", f"restored copy {new_id}: held by {before}, now by {after}", now, None, None, None])
    print(f"restored copy {new_id}: held by {before}, now by {after}" + ("" if ok else ": FAILED"))
    return ok


def restore(set_id, item_id, ledger_db, confirm, portals=None, now=None, out_dir=None):
    """Restores one item this ledger deleted. Returns the result rows."""
    import delete_live
    from delete_ledger import connect
    now = now or datetime.datetime.now()
    if confirm != set_id:
        delete_live.refuse(f"--confirm must repeat the set id ({set_id}).")
    with connect(ledger_db) as con:
        delete_live.ensure_columns(con)
        con.execute(RESTORE_SCHEMA)
        if not con.execute("SELECT 1 FROM DELETE_Action WHERE set_id = ? AND target_id = ? AND phase = 'live' AND result = 'deleted'",
                           [set_id, item_id]).fetchone():
            delete_live.refuse(f"set {set_id} has not deleted item {item_id}: only items this ledger deleted are restored.")
        again = con.execute("SELECT restored_id FROM DELETE_Restore WHERE set_id = ? AND item_id = ? AND passed", [set_id, item_id]).fetchone()
        if again:
            delete_live.refuse(f"{item_id} was restored already, as {again[0]}, and its check passed.")
        was = con.execute("""SELECT item_owner, access, group_ids, lifeboat_item_id, title, item_type FROM LIFEBOAT_Check WHERE item_id = ?
                             ORDER BY checked_at DESC LIMIT 1""", [item_id]).fetchone()
    if not was or not was[3]:
        delete_live.refuse(f"no backup check of {item_id} names its Lifeboat copy.")
    owner, access, gids, lb_id, title, typ = was
    gids = json.loads(gids) if gids else []
    if portals is None:
        import lifeboat_check
        portals = Portals(db.agol_gis(personal=True), lifeboat_check.lifeboat_gis())
    if portals.in_agol(item_id):
        delete_live.refuse(f"{item_id} is in ArcGIS Online (perhaps restored from the recycle bin); nothing to restore.")
    run_id = f"{now:%Y%m%d-%H%M%S}-restore"
    out_dir = out_dir or os.path.join(db.reports_dir(), "runs", run_id)
    os.makedirs(out_dir, exist_ok=True)
    out = delete_live.Progress(ledger_db, out_dir)   # each row written as it happens (7 December 2026)

    def record(phase, result, message, ev=None):
        out.append({"set_id": set_id, "run_id": run_id, "phase": phase, "target_kind": "item", "target_id": item_id, "title": title,
                    "owner": owner, "item_type": typ, "action": phase, "result": result, "message": message,
                    "acted_at": datetime.datetime.now(), "evidence_sha256": ev})

    print(f"reading the Lifeboat copy {lb_id} ...", flush=True)
    lb_item = portals.lifeboat_item(lb_id)
    if lb_item is None:
        record("restore", "restore failed", f"the Lifeboat copy {lb_id} is not in the Lifeboat")
    else:
        try:
            print(f"copying it to ArcGIS Online under {owner} ...", flush=True)
            new, made = portals.clone(lb_item, owner)
            shared, missing = portals.share(new, access, gids)
            new_url = portals.item_url("agol", new.id)
            record("restore", "restored", f"as {new.id} ({new_url}); shared {access or 'private'}"
                   + (f" and with {len(shared)} group(s)" if shared else "") + (f"; {len(missing)} group(s) no longer exist" if missing else "")
                   + (f"; {len(made) - 1} more item(s) copied with it: {', '.join(i for i in made if i != new.id)}" if len(made) > 1 else ""))
            print(f"checking the restored copy {new.id} against the Lifeboat copy ...", flush=True)
            rf, lf = portals.facts(new), portals.facts(lb_item)
            tests, detail = compare_restored(rf, lf)
            if hasattr(portals, "owner_of"):   # the copy is the owner's, not the administrator's who ran the restore
                held_by = portals.owner_of(new)
                tests["owner"] = (held_by or "").lower() == owner.lower()
                detail["owner"] = [held_by, owner]
            ok = all(v for v in tests.values() if v is not None)
            failed = ", ".join(k for k, v in tests.items() if v is False)
            ev = {"restored_at": datetime.datetime.now().isoformat(timespec="seconds"), "set_id": set_id, "item_id": item_id,
                  "restored": {"id": new.id, "url": new_url, "owner": owner, "access": access, "groups": shared, "groups_missing": missing},
                  "lifeboat": {"id": lb_id, "url": portals.item_url("lifeboat", lb_id)}, "copied_with_it": made,
                  "tests": tests, "detail": detail}
            import lifeboat_check
            text, sha = lifeboat_check.sealed(ev)
            record("restore-check", "passed" if ok else "failed", "every test passed" if ok else f"failed: {failed}", sha)
            with connect(ledger_db) as con:
                con.execute(RESTORE_SCHEMA)
                con.execute("INSERT INTO DELETE_Restore VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            [set_id, run_id, item_id, new.id, new_url, lb_id, portals.item_url("lifeboat", lb_id), owner, now, ok, failed, text, sha])
            if hasattr(portals, "works"):   # does it work as it did before the delete (kubernetes-config#258)
                import item_works
                print(f"checking the restored copy {new.id} works as before the delete ...", flush=True)
                try:
                    after = portals.works(new)
                    with connect(ledger_db) as con:
                        before = item_works.before_picture(con, set_id, item_id)
                        item_works.record(con, set_id, run_id, "restore", item_id, new.id, after)
                    good, said = item_works.compare(before, after)
                    record("works-check", {True: "works as before", False: "worse than before"}.get(good, "no picture from before"), said)
                except Exception as e:
                    record("works-check", "not checked", str(e)[:500])
        except Exception as e:
            record("restore", "restore failed", str(e)[:500])
    delete_live.save(out, ledger_db, out_dir, set_id, run_id)
    return out
