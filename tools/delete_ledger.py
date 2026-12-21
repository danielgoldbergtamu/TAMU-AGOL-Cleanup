"""The deletion ledger: why every set of items or accounts was put up for deletion, who approved it, and what
happened to each one (Dan, 7 December 2026: "record a reason for each set of data and user deletes that we do so that
we can keep track of why things were removed"; TamuGeoInnovation/kubernetes-config#230).

Two tables, append-only (nothing in them is ever changed or deleted, like the rest of the project's history):

  DELETE_Set     one row per set: its reason (a code from REASONS and the maintainer's words), who approved it, when,
                 and in what words, the file it came from (name and SHA-256) and what that file said it was (its
                 "# PROPOSED" line), and its size when recorded.
  DELETE_Action  one row per item or account per run of the set: the dry run or the live run, what was (or would be)
                 done, and why anything was skipped.

They live in the Lifeboat check's database (data/lifeboat-check.duckdb, --db), so tools/lifeboat_export.py and
kubernetes-config's 16-send-lifeboat-check.ps1 hand them to the cluster with the check's results, and the site's
"Removals done" page shows them. Since phase 5 of kubernetes-config#289 (D-0182), every command also copies them into
the cluster's Postgres (schema ledger, tools/ledger_pg.py), and dry and live runs read their facts about accounts and
items from Postgres (--serve postgres, the default) rather than a downloaded DuckDB copy (retired in phase 6, D-0184). They name people and items: never in a repository or an email.

new-set and dry-run delete nothing. `live` runs the set against ArcGIS Online (tools/delete_live.py,
kubernetes-config#237), and only after the maintainer has written, in chat and in his own words, that he has reviewed
that specific set and it is safe to run (CLAUDE.md, "Deleting"). Recording an approval quote here is a record of that
approval, never a substitute for it.

    python tools/delete_ledger.py new-set --csv PROPOSED-deletions_....csv --reason-code test-delete \\
        --reason "First restore test: one item of each kind" --approved-by "Dan Goldberg" \\
        --approved-on 2026-12-08 --approval-quote "<his words in chat>"
    python tools/delete_ledger.py dry-run --set <set id> --csv PROPOSED-deletions_....csv
    python tools/delete_ledger.py live --set <set id> --csv PROPOSED-deletions_....csv \\
        --confirm <set id>          # ONLY on the maintainer's go-ahead in chat for this set and this run
    python tools/delete_ledger.py restore --set <set id> --item <deleted item id> --confirm <set id>
    python tools/delete_ledger.py list
"""
import argparse
import csv
import datetime
import getpass
import hashlib
import io
import os
import socket
import sys
import traceback

import duckdb

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import agol_db as db  # noqa: E402

# the reasons a set may be removed for: accepted by the maintainer, 7 December 2026 ("fine as they are. We can continue
# to grow them as we go through more and more cases"). Add a code here when a new kind of case comes up.
REASONS = {
    "departed-backed-up": "Owner has left the university, and every item is confirmed in the Lifeboat",
    "empty-account": "Account with no items and no groups (CLAUDE.md, Deleting, rule 3)",
    "test-delete": "Test delete: the restore test before the first real set",
    "owner-request": "The owner, or their supervisor, asked for it",
    "duplicate": "Duplicate of an item that is kept",
    "stop-bot-views": "Content of departed owners taken off the web, so bots stop reading it and its last-viewed date means something again",
    "disable-departed": "Accounts of people who have left, disabled (reversible)",
    "other": "Other: the reason text says why",
}
# what a set does (kubernetes-config#239, 7 December 2026): every operation gets the same audit trail as a delete
OPERATIONS = ("delete", "make-private", "disable")
SET_COLUMNS = ["set_id", "created_at", "kind", "reason_code", "reason_text", "approved_by", "approved_on", "approval_quote", "source_file",
               "source_sha256", "criteria", "targets", "feature_gb", "file_gb", "recorded_by", "machine", "operation"]
SCHEMA = [
    """CREATE TABLE IF NOT EXISTS DELETE_Set (
        set_id VARCHAR PRIMARY KEY, created_at TIMESTAMP, kind VARCHAR, reason_code VARCHAR, reason_text VARCHAR,
        approved_by VARCHAR, approved_on VARCHAR, approval_quote VARCHAR, source_file VARCHAR, source_sha256 VARCHAR,
        criteria VARCHAR, targets INTEGER, feature_gb DOUBLE, file_gb DOUBLE, recorded_by VARCHAR, machine VARCHAR)""",
    """CREATE TABLE IF NOT EXISTS DELETE_Action (
        set_id VARCHAR, run_id VARCHAR, phase VARCHAR, target_kind VARCHAR, target_id VARCHAR, title VARCHAR,
        owner VARCHAR, item_type VARCHAR, feature_gb DOUBLE, file_gb DOUBLE, lifeboat_state VARCHAR,
        action VARCHAR, result VARCHAR, message VARCHAR, acted_at TIMESTAMP)""",
]


def read_set_file(path):
    """(kind, criteria line, rows, sha256) of a set file: the site's PROPOSED-deletions CSV (items) or its CSV of
    selected accounts (accounts)."""
    raw = open(path, "rb").read()
    text = raw.decode("utf-8-sig")
    lines = text.splitlines()
    criteria = lines[0].lstrip("# ").strip() if lines and lines[0].startswith("#") else ""
    body = "\n".join(lines[1:] if criteria else lines)
    rows = list(csv.DictReader(io.StringIO(body)))
    if not rows:
        raise SystemExit(f"{path} has no rows. Nothing was recorded.")
    cols = set(rows[0])
    kind = "items" if "item_id" in cols else "accounts" if {"key", "user"} <= cols else None
    if not kind:
        raise SystemExit(f"{path} is neither the site's proposed-deletions CSV nor its selected-accounts CSV.")
    return kind, criteria, rows, hashlib.sha256(raw).hexdigest()


def num(v):
    try:
        return float(v or 0)
    except ValueError:
        return 0.0


def connect(path):
    con = duckdb.connect(path)
    for s in SCHEMA:
        con.execute(s)
    con.execute("ALTER TABLE DELETE_Set ADD COLUMN IF NOT EXISTS operation VARCHAR")   # older sets: delete
    return con


def new_set(args):
    if args.reason_code not in REASONS:
        raise SystemExit(f"--reason-code must be one of {', '.join(REASONS)}. Nothing was recorded.")
    for name in ("reason", "approved_by", "approved_on", "approval_quote"):
        if not (getattr(args, name) or "").strip():
            raise SystemExit(f"--{name.replace('_', '-')} is required. Nothing was recorded.")
    kind, criteria, rows, sha = read_set_file(args.csv)
    now = datetime.datetime.now()
    args.operation = getattr(args, "operation", None) or "delete"
    if args.operation == "disable" and kind != "accounts":
        raise SystemExit("A disable set lists accounts: use the Accounts page's CSV, not an items file. Nothing was recorded.")
    set_id = f"{now:%Y%m%d}-{args.reason_code}-{sha[:8]}"
    with connect(args.db) as con:
        if con.execute("SELECT 1 FROM DELETE_Set WHERE source_sha256 = ?", [sha]).fetchone():
            raise SystemExit(f"This file is recorded already, as set {con.execute('SELECT set_id FROM DELETE_Set WHERE source_sha256 = ?', [sha]).fetchone()[0]}.")
        con.execute(f"INSERT INTO DELETE_Set ({', '.join(SET_COLUMNS)}) VALUES ({', '.join('?' * len(SET_COLUMNS))})",
                    [set_id, now, kind, args.reason_code, args.reason.strip(), args.approved_by.strip(), args.approved_on.strip(),
                     args.approval_quote.strip(), os.path.basename(args.csv), sha, criteria, len(rows),
                     round(sum(num(r.get("feature_gb")) for r in rows), 4), round(sum(num(r.get("file_gb")) for r in rows), 4),
                     getpass.getuser(), socket.gethostname(), args.operation])
    print(f"Recorded set {set_id}: {args.operation}, {len(rows)} {kind}, reason {args.reason_code}. Nothing was changed.")
    print(set_id)
    return set_id


def plan(kind, row, protected):
    """(target id, title, owner, type, lifeboat state, action, why) for one row of a set."""
    if kind == "items":
        owner, state = row.get("owner", ""), (row.get("lifeboat_backup") or "not checked")
        if owner.strip().lower() in protected:
            return row["item_id"], row.get("title", ""), owner, row.get("item_type", ""), state, "would skip", "owner's account is protected"
        if state != "confirmed":
            return row["item_id"], row.get("title", ""), owner, row.get("item_type", ""), state, "would skip", "Lifeboat backup not confirmed"
        return row["item_id"], row.get("title", ""), owner, row.get("item_type", ""), state, "would delete", "Lifeboat backup confirmed; rechecked before a live run (5A)"
    user = row.get("user", "")
    items, backed = int(num(row.get("lb_items"))), int(num(row.get("lb_backed")))
    state = "no items" if not items else f"{backed} of {items} items backed up"
    if user.strip().lower() in protected or (row.get("protected") or "").strip() not in ("", "None", "false", "False"):
        return row.get("key", user), "", user, "account", state, "would skip", "protected account"
    if items and backed < items:
        return row.get("key", user), "", user, "account", state, "would skip", "not every item is confirmed in the Lifeboat"
    groups = int(num(row.get("groups_owned")))
    why = "every item confirmed in the Lifeboat" if items else "no items" + ("" if groups else " and no groups (rule 3)")
    if groups:   # the live run deletes them first, each only if it is in the Lifeboat; otherwise it keeps the account
        why += f"; owns {groups} group{'s' if groups != 1 else ''}, deleted first if each is in the Lifeboat"
    return row.get("key", user), "", user, "account", state, "would delete", why


def dry_run(args):
    kind, _, rows, sha = read_set_file(args.csv)
    with connect(args.db) as con:
        s = con.execute("SELECT kind, source_sha256, COALESCE(operation, 'delete') FROM DELETE_Set WHERE set_id = ?", [args.set]).fetchone()
        if not s:
            raise SystemExit(f"No set {args.set}. Record it first with new-set.")
        if s[1] != sha:
            raise SystemExit("This file is not the one recorded for the set (its SHA-256 differs). Nothing was recorded.")
        protected = db.protected_accounts()
        now = datetime.datetime.now()
        run_id = f"{now:%Y%m%d-%H%M%S}-dry-run"
        import delete_live
        delete_live.ensure_columns(con)
        if s[2] != "delete":
            return dry_run_op(args, con, s[2], kind, rows, protected, now, run_id)
        # the set's owners looked up again in Entra, now, and stored (DELETE_EntraRecheck): the dry run shows what the live
        # run's own recheck would find (kubernetes-config#345, D-0206)
        facts = (delete_live.recheck_owners(delete_live.set_owners(kind, rows), delete_live.facts_for(args.serve), args.db,
                                            args.set, run_id, "dry-run", now, con=con)[0] if args.serve else None)
        paths = path_of(kind, rows, args.serve, con, now.date(), facts) if args.serve else {}
        held = facts.hold if facts else (lambda _: None)
        works = works_picture(con, args.set, run_id, kind)
        out = []
        for r_ in rows:
            tid, title, owner, typ, state, action, why = plan(kind, r_, protected)
            path, note, notice_over = paths.get((owner or "").strip().lower(), ("", "", True))
            has_items = kind == "items" or num(r_.get("lb_items")) > 0
            if action == "would delete" and facts and facts.current(owner or ""):   # as the live run: left alone
                action, why = "would skip", "the owner is current on this run's Entra recheck"
            elif action == "would delete" and held(owner or ""):
                action, why = "would skip", held(owner or "")
            elif action == "would delete" and path == "normal" and not notice_over:
                action, why = "would skip", f"the 30-day notice is not over (normal path: {note})"
            elif action == "would delete" and path == "normal" and has_items:
                action, why = "would make private", f"{why}; normal path, deleted a week later ({note})"
            elif action == "would delete" and path == "normal":
                why += f"; normal path ({note})"
            elif action == "would delete" and path == "unreachable":
                why += "; unreachable owner: no week, no notice"
            if action in ("would delete", "would make private"):
                why += works(tid)
            if facts:   # the run's own Entra lookup of the owner (kubernetes-config#345): stored in DELETE_EntraRecheck
                why += delete_live.entra_note(facts, owner or "")
            out.append([args.set, run_id, "dry-run", kind[:-1], tid, title, owner, typ, num(r_.get("feature_gb")), num(r_.get("file_gb")),
                        state, action, "not run (dry run)", why, now, path, None, None])
        con.executemany(f"INSERT INTO DELETE_Action ({', '.join(delete_live.ACTION_COLUMNS)}) VALUES ({', '.join('?' * len(delete_live.ACTION_COLUMNS))})", out)
    would = sum(1 for o in out if o[11] in ("would delete", "would make private"))
    print(f"Dry run {run_id} of set {args.set}: {sum(1 for o in out if o[11] == 'would delete')} would be deleted now, "
          f"{sum(1 for o in out if o[11] == 'would make private')} made private first, {len(out) - would} skipped. Nothing was deleted.")


def works_picture(con, set_id, run_id, kind):
    """For an item set: a function that checks an item works now and records the picture in DELETE_Works, to compare
    with after a restore (kubernetes-config#258: Dan, 7 December 2026, "I probably should have tested that the map
    displayed before we deleted it"). Read-only, as the service account. Returns the text for the dry run's message."""
    if kind != "items":
        return lambda _: ""
    import item_works
    gis = []

    def check(item_id):
        try:
            if not gis:
                gis.append(db.agol_gis())
            item = gis[0].content.get(item_id)
            if item is None:
                return "; works check: not found in ArcGIS Online"
            res = item_works.check(gis[0], item)
            item_works.record(con, set_id, run_id, "dry-run", item_id, item_id, res)
            print(f"  {item_id}: {res['summary']}", flush=True)
            return f"; before the delete, {res['summary']}"
        except Exception as e:
            return f"; works check failed: {str(e)[:200]}"
    return check


def dry_run_op(args, con, operation, kind, rows, protected, now, run_id):
    """The dry run of a make-private or disable set: per account (or item), what the live run would do. Which items are
    shared is read only by the live run, from ArcGIS Online."""
    import delete_live
    if not args.serve:
        raise SystemExit("A make-private or disable dry run needs --serve (today's site database), to leave out current accounts. "
                         "Nothing was recorded.")
    facts, _ = delete_live.recheck_owners(delete_live.set_owners(kind, rows), delete_live.facts_for(args.serve), args.db,
                                          args.set, run_id, "dry-run", now, con=con)
    paths = path_of(kind, rows, args.serve, con, now.date(), facts)

    def shared(owner):
        if facts.shared_items is None:
            return "every item it owns shared with the organization or the public (no item report: the live run reads every item); "
        return f"{len(facts.shared_items.get(delete_live.norm(owner), []))} item(s) shared with the organization or the public on {facts.item_report}; "
    out = []
    for r_ in rows:
        owner = (r_.get("owner") if kind == "items" else r_.get("user") or r_.get("key") or "").strip()
        tid = r_.get("item_id") if kind == "items" else r_.get("key") or owner
        a = facts.account(owner)
        if owner.lower() in protected or (a.get("protected") or "").strip() not in ("", "None", "false", "False"):
            action, why = "would skip", "protected account"
        elif facts.current(owner):
            action, why = "would skip", "current on this run's Entra recheck"
        elif facts.hold(owner):
            action, why = "would skip", facts.hold(owner)
        elif operation == "disable":
            action, why = "would disable", f"{shared(owner)}made private first (4A); reversible"
        elif kind == "items":
            action, why = "would make private", "if shared with the organization or the public; groups kept; reversible"
        else:
            action, why = "would make private", f"{shared(owner)}groups kept; reversible"
        out.append([args.set, run_id, "dry-run", kind[:-1], tid, r_.get("title", ""), owner, r_.get("item_type", "account" if kind == "accounts" else ""),
                    num(r_.get("feature_gb")), num(r_.get("file_gb")), r_.get("lifeboat_backup", ""), action, "not run (dry run)", why, now,
                    paths.get(owner.lower(), ("",))[0], None, None])
    con.executemany(f"INSERT INTO DELETE_Action ({', '.join(delete_live.ACTION_COLUMNS)}) VALUES ({', '.join('?' * len(delete_live.ACTION_COLUMNS))})", out)
    would = sum(1 for o in out if o[11] != "would skip")
    print(f"Dry run {run_id} of {operation} set {args.set}: {would} would be changed, {len(out) - would} skipped. Nothing was changed.")


def path_of(kind, rows, serve, con, today, facts=None):
    """{owner (lower): (path, why not unreachable, 30-day notice over)} from the site's database, with the run's Entra
    recheck applied when facts are given (the live run decides again from ArcGIS Online, its own Entra recheck and a
    fresh Lifeboat recheck, item by item: D-0196, D-0206)."""
    import delete_live
    facts = facts or delete_live.facts_for(serve)
    owners = {(r.get("owner") if kind == "items" else r.get("user") or r.get("key") or "").strip().lower() for r in rows}
    owned = {}
    for i, w in facts.item_owner.items():
        owned.setdefault((w or "").lower(), []).append(i)
    out = {}
    for o in owners:
        ok, why = delete_live.unreachable(o, facts, today)
        if ok:
            mine = owned.get(o, [])
            deps = delete_live.current_dependents(mine, facts.item_groups, facts, deleting=mine)
            if deps:
                ok, why = False, ["someone current depends on it"]
        out[o] = ("unreachable", "", True) if ok else ("normal", "; ".join(why), facts.account(o).get("status") == delete_live.NOTICE_OVER)
    return out


def live(args):
    """Runs the set against ArcGIS Online. Only on the maintainer's go-ahead in chat for this set and run."""
    import delete_live
    with connect(args.db) as con:
        op = (con.execute("SELECT COALESCE(operation, 'delete') FROM DELETE_Set WHERE set_id = ?", [args.set]).fetchone() or ["delete"])[0]
    overrides = [o.strip() for o in (args.override or "").split(",") if o.strip()]
    if overrides:   # said out loud, and the set id typed again, before anything runs (kubernetes-config#241)
        if op != "delete":
            raise SystemExit("--override is for delete sets only. Nothing was changed.")
        print(f"This run of set {args.set} OVERRIDES: {', '.join(overrides)}. Each is recorded on every row it changes.")
        if input("Type the set id again to run with these overrides: ").strip() != args.set:
            raise SystemExit("Not confirmed. Nothing was changed.")
    if op == "delete":
        delete_live.run(args.set, args.csv, args.db, args.serve, args.confirm, cap=args.cap, limit=args.limit, permanent=args.permanent,
                        overrides=overrides, layer_checks=not args.no_layer_checks)
    else:
        delete_live.run_op(args.set, args.csv, args.db, args.serve, args.confirm, op, cap=args.cap, limit=args.limit, read_all=args.all_items)


def restore(args):
    """Restores an item this ledger deleted, from the Lifeboat, and checks it (kubernetes-config#241)."""
    import delete_restore
    if args.all and args.again:
        raise SystemExit("--again is for one item (--item), not --all. Nothing was changed.")
    if args.all:
        delete_restore.restore_set(args.set, args.db, args.confirm, to=args.to)
    else:
        delete_restore.restore(args.set, args.item, args.db, args.confirm, to=args.to, again=args.again)


def give_back(args):
    """A restored copy an earlier restore left in the administrator's content, given to its owner (7 December 2026)."""
    import delete_restore
    delete_restore.give_back(args.set, args.item, args.db, args.confirm, to=args.to)


def undo(args):
    """Puts back what a make-private or disable run changed, or with --all-runs every run of the set, newest first. Only on
    the maintainer's go-ahead in chat."""
    import delete_live
    if bool(args.run) == bool(args.all_runs):
        raise SystemExit("Give --run <run id> or --all-runs, not both. Nothing was changed.")
    if args.run:
        delete_live.undo(args.set, args.run, args.db, args.confirm)
        return
    with connect(args.db) as con:
        runs = [r for (r,) in con.execute("""SELECT run_id FROM DELETE_Action WHERE set_id = ? AND phase = 'live'
                                             AND result IN ('made private', 'disabled') GROUP BY run_id ORDER BY MIN(acted_at) DESC""",
                                          [args.set]).fetchall()]
    if not runs:
        raise SystemExit(f"No run of set {args.set} made anything private or disabled anything. Nothing was changed.")
    for r in runs:
        out = delete_live.undo(args.set, r, args.db, args.confirm)
        print(f"undid run {r}: " + ", ".join(f"{k} {v}" for k, v in sorted(_count(o["result"] for o in out).items())))


def _count(values):
    c = {}
    for v in values:
        c[v] = c.get(v, 0) + 1
    return c


def list_sets(args):
    """Each set (operation, size, reason, approval date), then each of its runs: phase, when, and what happened."""
    with connect(args.db) as con:
        sets = con.execute("SELECT set_id, COALESCE(operation, 'delete'), kind, targets, reason_code, approved_on FROM DELETE_Set ORDER BY created_at").fetchall()
        for set_id, op, kind, n, code, on in sets:
            print(f"{set_id}	{op}	{n} {kind}	{code}	approved {on}")
            for run_id, phase, at, summary in con.execute("""SELECT run_id, any_value(phase), MIN(acted_at),
                    string_agg(result || ' ' || k, ', ') FROM (SELECT run_id, phase, acted_at, result, COUNT(*) OVER (PARTITION BY run_id, result) AS k
                    FROM DELETE_Action WHERE set_id = ?) GROUP BY run_id ORDER BY 3""", [set_id]).fetchall():
                print(f"    {run_id}	{phase}	{at:%Y-%m-%d %H:%M}	" + ", ".join(sorted(set(summary.split(", ")))))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--db", default=os.path.join(db.SCRIPT_DIR, "data", "lifeboat-check.duckdb"))
    sub = ap.add_subparsers(dest="cmd", required=True)
    n = sub.add_parser("new-set", help="record a set: its file, reason and approval (deletes nothing)")
    n.add_argument("--csv", required=True)
    n.add_argument("--operation", choices=OPERATIONS, default="delete",
                   help="what the set does: delete, make-private (content off the web, groups kept) or disable (accounts; content made private too)")
    n.add_argument("--reason-code", required=True, choices=list(REASONS))
    n.add_argument("--reason", required=True, help="why, in the maintainer's words")
    n.add_argument("--approved-by", required=True)
    n.add_argument("--approved-on", required=True, help="the date of the approval")
    n.add_argument("--approval-quote", required=True, help="the approval, word for word")
    d = sub.add_parser("dry-run", help="record what a run of the set would do (deletes nothing)")
    d.add_argument("--set", required=True)
    d.add_argument("--csv", required=True)
    d.add_argument("--serve", default="postgres",
                   help="where the facts about accounts and items are read, to show which path each owner takes: postgres "
                        "(default: the cluster's, through kubectl; D-0182) or a DuckDB file holding the same tables (the tests)")
    l_ = sub.add_parser("live", help="run the set against ArcGIS Online: ONLY on the maintainer's go-ahead in chat")
    l_.add_argument("--set", required=True)
    l_.add_argument("--csv", required=True)
    l_.add_argument("--serve", default="postgres",
                    help="where the facts are read: postgres (default: the cluster's; the set's owners are looked up again in Entra by the run) or a DuckDB "
                         "file holding the same tables (the tests)")
    l_.add_argument("--confirm", required=True, help="the set id again")
    l_.add_argument("--cap", type=int, default=200, help="most changes (made private, deleted) in this run")
    l_.add_argument("--limit", type=int, help="only the first N rows of the set (the restore test: 1)")
    l_.add_argument("--permanent", action="store_true", help="delete permanently instead of to the recycle bin")
    l_.add_argument("--no-layer-checks", action="store_true",
                    help="the Lifeboat recheck skips feature services' layer structure, counts and first features (ancient "
                         "accounts whose layers cannot have changed since the sweep checked them; recorded in the evidence)")
    l_.add_argument("--all-items", action="store_true", help="make-private or disable: read every item each account owns from ArcGIS "
                                                            "Online, not only those the newest item report shows shared")
    l_.add_argument("--override", help="for this run only, comma-separated: notice (the 30-day notice), week (delete at once, "
                                       "no private-and-wait week), current-owner (the owner is current). A failed Lifeboat recheck never")
    u_ = sub.add_parser("undo", help="put back what a make-private or disable run changed: ONLY on the maintainer's go-ahead in chat")
    u_.add_argument("--set", required=True)
    u_.add_argument("--run", help="the run id to undo (delete_ledger.py list shows each set's runs)")
    u_.add_argument("--all-runs", action="store_true", help="undo every run of the set, newest first")
    u_.add_argument("--confirm", required=True, help="the set id again")
    r_ = sub.add_parser("restore", help="copy an item this ledger deleted back from the Lifeboat to ArcGIS Online, and check it")
    r_.add_argument("--set", required=True)
    which = r_.add_mutually_exclusive_group(required=True)
    which.add_argument("--item", help="the deleted item's id")
    which.add_argument("--all", action="store_true", help="every item the set deleted that is not restored yet")
    r_.add_argument("--again", action="store_true", help="with --item: restore an item again whose restored copy has since "
                                                       "been deleted from ArcGIS Online (refused if that copy is still there)")
    r_.add_argument("--confirm", required=True, help="the set id again")
    r_.add_argument("--to", default="auto",
                    help="owner: the owner's account; me: your account, in a folder named for the owner; user:<account>: "
                         "another account (a supervisor), in a folder named for the owner; auto (default): the owner if "
                         "the account still exists, otherwise me")
    g_ = sub.add_parser("give-back", help="give a restored copy left in the administrator's content to its owner: ONLY on "
                                          "the maintainer's go-ahead in chat")
    g_.add_argument("--set", required=True)
    g_.add_argument("--item", required=True, help="the deleted item's id (its restored copy is found in DELETE_Restore)")
    g_.add_argument("--confirm", required=True, help="the set id again")
    g_.add_argument("--to", default="auto", help="as for restore: owner, me, user:<account> or auto")
    sub.add_parser("list", help="the recorded sets")
    args = ap.parse_args(argv)
    run = {"new-set": new_set, "dry-run": dry_run, "live": live, "undo": undo, "restore": restore, "give-back": give_back, "list": list_sets}[args.cmd]
    if args.cmd == "list":
        return run(args)
    # Everything a command prints, errors and tracebacks included, also goes to a log file, so a run that stops part way
    # still leaves a record (the maintainer, 7 December 2026: the first live run stopped with errors on screen only).
    log_dir = os.path.join(db.reports_dir(), "runs", "logs")
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, f"{datetime.datetime.now():%Y%m%d-%H%M%S}-{args.cmd}-{getattr(args, 'set', '') or 'set'}.log")
    with open(log_path, "w", encoding="utf-8") as log:
        log.write(f"delete_ledger.py {' '.join(argv if argv is not None else sys.argv[1:])}" + chr(10))
        out, err = sys.stdout, sys.stderr
        sys.stdout, sys.stderr = _Tee(out, log), _Tee(err, log)
        try:
            return run(args)
        except SystemExit as e:
            if e.code not in (None, 0):
                print(e.code, file=sys.stderr)
                raise SystemExit(1) from None
            raise
        except BaseException:
            traceback.print_exc()
            raise SystemExit(1) from None
        finally:
            # the ledger into Postgres, whatever happened (D-0182, 3A); the file here stays the record
            import ledger_pg
            if ledger_pg.wanted(args.db):
                ledger_pg.push_file(args.db)
            sys.stdout, sys.stderr = out, err
            print(f"(this output is also in {log_path})")


class _Tee:
    """Writes to the screen and to the run's log."""
    def __init__(self, screen, log):
        self.screen, self.log = screen, log

    def write(self, text):
        self.screen.write(text)
        self.log.write(text)
        self.log.flush()
        return len(text)

    def flush(self):
        self.screen.flush()
        self.log.flush()

    def __getattr__(self, name):
        return getattr(self.screen, name)


if __name__ == "__main__":
    main()
