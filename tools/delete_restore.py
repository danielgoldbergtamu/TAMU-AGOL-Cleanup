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

    def me(self):
        if not hasattr(self, "_me"):   # asked once, not once per item of a whole-set restore
            self._me = self.agol.users.me.username
        return self._me

    def user_exists(self, name):
        known = self.__dict__.setdefault("_exists", {})
        if name not in known:
            known[name] = self.agol.users.get(name) is not None
        return known[name]

    def clone(self, lb_item, owner, folder=None):
        new = self.agol.content.clone_items([lb_item], owner=owner, copy_data=True)
        mine = [n for n in new if n.type == lb_item.type] or new
        if not mine:
            raise RuntimeError("clone_items made nothing")
        # clone_items(owner=...) put the copies in the signed-in administrator's own content, not the owner's (7 December
        # 2026, both restore tests): each copy is given to the owner, and the restore-check tests who holds it
        for n in new:
            self.place(n, owner, folder)
        return self.agol.content.get(mine[0].id), [n.id for n in new]

    def place(self, item, owner, folder=None):
        """The item put where the restore sends it: owner's root folder, or (folder given) that folder of owner's,
        created if missing. Only restored copies are placed."""
        if folder:
            self.agol.content.folders.create(folder, owner=owner, exist_ok=True)
        if (item.owner or "").lower() != owner.lower():
            if not item.reassign_to(owner, folder):
                raise RuntimeError(f"could not give {item.id} to {owner}")
        elif folder:
            item.move(self.agol.content.folders.get(folder, owner=owner))

    def give_to(self, item, owner):
        self.place(item, owner)

    def where(self, item):
        """(the account holding the item, its folder's name or "" for the root folder)."""
        it = self.agol.content.get(item.id)
        name = ""
        if getattr(it, "ownerFolder", None):
            r = self.agol._con.get(f"{self.agol._portal.resturl}content/users/{it.owner}", {"f": "json"})
            name = next((f["title"] for f in r.get("folders", []) if f["id"] == it.ownerFolder), it.ownerFolder)
        return it.owner, name

    def owner_of(self, item):
        return self.where(item)[0]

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


def give_back(set_id, item_id, ledger_db, confirm, portals=None, to="auto"):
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
    before = portals.where(item)
    dest_owner, dest_folder, _ = destination(portals, owner, to)
    portals.place(item, dest_owner, dest_folder)
    after = portals.where(item)
    ok = (after[0] or "").lower() == dest_owner.lower() and (after[1] or "") == (dest_folder or "")
    now = datetime.datetime.now()
    with connect(ledger_db) as con:
        delete_live.ensure_columns(con)
        con.execute(f"INSERT INTO DELETE_Action ({', '.join(delete_live.ACTION_COLUMNS)}) VALUES ({', '.join('?' * len(delete_live.ACTION_COLUMNS))})",
                    [set_id, f"{now:%Y%m%d-%H%M%S}-give-back", "give-back", "item", item_id, title, owner, None, None, None, None,
                     "give to owner" if dest_folder is None else "move to folder", "given" if ok else "failed", f"restored copy {new_id}: was {before[0]} {before[1] or '(root)'}, now {after[0]} {after[1] or '(root)'}", now, None, None, None])
    print(f"restored copy {new_id}: was {before}, now {after}" + ("" if ok else ": FAILED"))
    return ok


DESTINATIONS = ("auto", "owner", "me", "user:<account>")


def check_to(to):
    if to not in ("auto", "owner", "me") and not (to.startswith("user:") and to[5:].strip()):
        raise SystemExit(f"--to is one of {', '.join(DESTINATIONS)}")


def destination(portals, owner, to):
    """(account, folder or None, words) for --to, or refused:
    owner           the owner's account, root folder; refused if it no longer exists
    me              the account running the restore, a folder named for the owner
    user:<account>  another account (a supervisor who wants it, Dan, 7 December 2026), a folder named for the owner;
                    refused if that account does not exist
    auto            owner if the account still exists, otherwise me"""
    import delete_live
    check_to(to)
    exists = portals.user_exists(owner)
    if to == "owner" and not exists:
        delete_live.refuse(f"{owner} no longer has an account; use --to me or --to user:<account>.")
    if to.startswith("user:"):
        other = to[5:].strip()
        if not portals.user_exists(other):
            delete_live.refuse(f"there is no account {other}; nothing was restored.")
        return other, owner, f"{other}'s folder {owner}"
    if to == "owner" or (to == "auto" and exists):
        return owner, None, f"{owner}'s content"
    me = portals.me()
    return me, owner, f"{me}'s folder {owner}" + ("" if exists else f" ({owner} has no account)")


def deleted_items(con, set_id):
    """The items a set's live runs deleted that have no restored copy whose check passed, oldest delete first."""
    con.execute(RESTORE_SCHEMA)
    # items only: an account set also records its deleted groups and the account, which are not restored from here
    return [r[0] for r in con.execute("""SELECT target_id FROM DELETE_Action WHERE set_id = ? AND phase = 'live' AND result = 'deleted'
        AND target_kind = 'item' AND target_id NOT IN (SELECT item_id FROM DELETE_Restore WHERE set_id = ? AND passed)
        GROUP BY target_id ORDER BY MIN(acted_at), target_id""", [set_id, set_id]).fetchall()]


def restore_set(set_id, ledger_db, confirm, portals=None, now=None, out_dir=None, to="auto"):
    """Restores every item the set deleted that is not restored yet (Dan, 7 December 2026: one command for the whole set,
    copied from the site). One sign-in for all; an item that is refused (its owner gone with --to owner, back in
    ArcGIS Online already) is reported and the next one goes on. Returns {item: "restored" | "check failed" | refusal}."""
    check_to(to)
    import delete_live
    from delete_ledger import connect
    if confirm != set_id:
        delete_live.refuse(f"--confirm must repeat the set id ({set_id}).")
    with connect(ledger_db) as con:
        items = deleted_items(con, set_id)
    if not items:
        delete_live.refuse(f"set {set_id} has no deleted item left to restore.")
    if portals is None:
        import lifeboat_check
        portals = Portals(db.agol_gis(personal=True), lifeboat_check.lifeboat_gis())
    outcome = {}
    for i, iid in enumerate(items, 1):
        print(f"[{i}/{len(items)}] {iid}", flush=True)
        try:
            rows_ = restore(set_id, iid, ledger_db, confirm, portals=portals, now=now, out_dir=out_dir, to=to)
            chk = [r for r in rows_ if r.get("phase") == "restore-check"]
            outcome[iid] = "restored" if chk and chk[-1]["result"] == "passed" else "check failed"
        except SystemExit as e:
            outcome[iid] = str(e)
        print(f"    {outcome[iid]}", flush=True)
    good = sum(v == "restored" for v in outcome.values())
    print(f"set {set_id}: {good} of {len(items)} restored and checked")
    return outcome


def restore(set_id, item_id, ledger_db, confirm, portals=None, now=None, out_dir=None, to="auto", again=False):
    """Restores one item this ledger deleted. Returns the result rows.
    to (Dan, 7 December 2026, chosen at run time): see destination()."""
    check_to(to)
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
        done = [r[0] for r in con.execute("SELECT restored_id FROM DELETE_Restore WHERE set_id = ? AND item_id = ? AND passed",
                                           [set_id, item_id]).fetchall()]
        if done and not again:
            delete_live.refuse(f"{item_id} was restored already, as {done[-1]}, and its check passed. If that copy has been "
                               "deleted since, restore it again with --again.")
        was = con.execute("""SELECT item_owner, access, group_ids, lifeboat_item_id, title, item_type FROM LIFEBOAT_Check WHERE item_id = ?
                             ORDER BY checked_at DESC LIMIT 1""", [item_id]).fetchone()
    if not was or not was[3]:
        delete_live.refuse(f"no backup check of {item_id} names its Lifeboat copy.")
    owner, access, gids, lb_id, title, typ = was
    gids = json.loads(gids) if gids else []
    if portals is None:
        import lifeboat_check
        portals = Portals(db.agol_gis(personal=True), lifeboat_check.lifeboat_gis())
    # --again (Dan, 7 December 2026, 1A): only when every earlier restored copy is gone from ArcGIS Online, so a
    # restore again never makes a second copy beside the first
    still = [r for r in done if again and portals.in_agol(r)]
    if still:
        delete_live.refuse(f"the restored copy {still[0]} is still in ArcGIS Online; --again is only for a copy that has been deleted.")
    if portals.in_agol(item_id):
        delete_live.refuse(f"{item_id} is in ArcGIS Online (perhaps restored from the recycle bin); nothing to restore.")
    dest_owner, dest_folder, where_to = destination(portals, owner, to)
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
            print(f"copying it to ArcGIS Online, into {where_to} ...", flush=True)
            new, made = portals.clone(lb_item, dest_owner, dest_folder)
            shared, missing = portals.share(new, access, gids)
            new_url = portals.item_url("agol", new.id)
            record("restore", "restored", f"as {new.id} ({new_url}) in {where_to}; shared {access or 'private'}"
                   + (f" and with {len(shared)} group(s)" if shared else "") + (f"; {len(missing)} group(s) no longer exist" if missing else "")
                   + (f"; {len(made) - 1} more item(s) copied with it: {', '.join(i for i in made if i != new.id)}" if len(made) > 1 else ""))
            print(f"checking the restored copy {new.id} against the Lifeboat copy ...", flush=True)
            rf, lf = portals.facts(new), portals.facts(lb_item)
            tests, detail = compare_restored(rf, lf)
            if hasattr(portals, "where"):   # the copy is where --to sent it (not left with whoever ran the restore)
                held_by, in_folder = portals.where(new)
                tests["owner"] = (held_by or "").lower() == dest_owner.lower() and (in_folder or "") == (dest_folder or "")
                detail["owner"] = {"held_by": held_by, "folder": in_folder, "expected": [dest_owner, dest_folder or ""]}
            ok = all(v for v in tests.values() if v is not None)
            failed = ", ".join(k for k, v in tests.items() if v is False)
            ev = {"restored_at": datetime.datetime.now().isoformat(timespec="seconds"), "set_id": set_id, "item_id": item_id,
                  "restored": {"id": new.id, "url": new_url, "owner": dest_owner, "folder": dest_folder, "original_owner": owner, "access": access, "groups": shared, "groups_missing": missing},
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
