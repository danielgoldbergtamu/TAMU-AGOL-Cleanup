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
"Removals done" page shows them. They name people and items: never in a repository or an email.

THIS TOOL DELETES NOTHING. It records sets and dry runs. A live run is refused: the delete step is not built, and
when it is, it runs only after the maintainer has written, in chat and in his own words, that he has reviewed that
specific set and it is safe to run (CLAUDE.md, "Deleting"). Recording an approval quote here is a record of that
approval, never a substitute for it.

    python tools/delete_ledger.py new-set --csv PROPOSED-deletions_....csv --reason-code test-delete \\
        --reason "First restore test: one item of each kind" --approved-by "Dan Goldberg" \\
        --approved-on 2026-12-08 --approval-quote "<his words in chat>"
    python tools/delete_ledger.py dry-run --set <set id> --csv PROPOSED-deletions_....csv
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
    "other": "Other: the reason text says why",
}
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
    return con


def new_set(args):
    if args.reason_code not in REASONS:
        raise SystemExit(f"--reason-code must be one of {', '.join(REASONS)}. Nothing was recorded.")
    for name in ("reason", "approved_by", "approved_on", "approval_quote"):
        if not (getattr(args, name) or "").strip():
            raise SystemExit(f"--{name.replace('_', '-')} is required. Nothing was recorded.")
    kind, criteria, rows, sha = read_set_file(args.csv)
    now = datetime.datetime.now()
    set_id = f"{now:%Y%m%d}-{args.reason_code}-{sha[:8]}"
    with connect(args.db) as con:
        if con.execute("SELECT 1 FROM DELETE_Set WHERE source_sha256 = ?", [sha]).fetchone():
            raise SystemExit(f"This file is recorded already, as set {con.execute('SELECT set_id FROM DELETE_Set WHERE source_sha256 = ?', [sha]).fetchone()[0]}.")
        con.execute("INSERT INTO DELETE_Set VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [set_id, now, kind, args.reason_code, args.reason.strip(), args.approved_by.strip(), args.approved_on.strip(),
                     args.approval_quote.strip(), os.path.basename(args.csv), sha, criteria, len(rows),
                     round(sum(num(r.get("feature_gb")) for r in rows), 4), round(sum(num(r.get("file_gb")) for r in rows), 4),
                     getpass.getuser(), socket.gethostname()])
    print(f"Recorded set {set_id}: {len(rows)} {kind}, reason {args.reason_code}. Nothing was deleted.")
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
    if not items and num(row.get("groups_owned")):
        return row.get("key", user), "", user, "account", state, "would skip", "owns groups"
    return row.get("key", user), "", user, "account", state, "would delete", "every item confirmed in the Lifeboat" if items else "no items and no groups (rule 3)"


def dry_run(args):
    kind, _, rows, sha = read_set_file(args.csv)
    with connect(args.db) as con:
        s = con.execute("SELECT kind, source_sha256 FROM DELETE_Set WHERE set_id = ?", [args.set]).fetchone()
        if not s:
            raise SystemExit(f"No set {args.set}. Record it first with new-set.")
        if s[1] != sha:
            raise SystemExit("This file is not the one recorded for the set (its SHA-256 differs). Nothing was recorded.")
        protected = db.protected_accounts()
        now = datetime.datetime.now()
        run_id = f"{now:%Y%m%d-%H%M%S}-dry-run"
        out = []
        for r_ in rows:
            tid, title, owner, typ, state, action, why = plan(kind, r_, protected)
            out.append([args.set, run_id, "dry-run", kind[:-1], tid, title, owner, typ, num(r_.get("feature_gb")), num(r_.get("file_gb")),
                        state, action, "not run (dry run)", why, now])
        con.executemany("INSERT INTO DELETE_Action VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", out)
    would = sum(1 for o in out if o[11] == "would delete")
    print(f"Dry run {run_id} of set {args.set}: {would} would be deleted, {len(out) - would} skipped. Nothing was deleted.")


def live(args):
    raise SystemExit("Live deletes are not built. Nothing was deleted. A live run needs the maintainer's written approval "
                     "of this specific set in chat (CLAUDE.md, Deleting).")


def list_sets(args):
    with connect(args.db) as con:
        for row in con.execute("""SELECT s.set_id, s.kind, s.targets, s.reason_code, s.approved_on,
                                          COUNT(DISTINCT a.run_id) FILTER (WHERE a.phase = 'dry-run'),
                                          COUNT(DISTINCT a.run_id) FILTER (WHERE a.phase = 'live')
                                   FROM DELETE_Set s LEFT JOIN DELETE_Action a USING (set_id) GROUP BY ALL ORDER BY 1""").fetchall():
            print(*row, sep="\t")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--db", default=os.path.join(db.SCRIPT_DIR, "data", "lifeboat-check.duckdb"))
    sub = ap.add_subparsers(dest="cmd", required=True)
    n = sub.add_parser("new-set", help="record a set: its file, reason and approval (deletes nothing)")
    n.add_argument("--csv", required=True)
    n.add_argument("--reason-code", required=True, choices=list(REASONS))
    n.add_argument("--reason", required=True, help="why, in the maintainer's words")
    n.add_argument("--approved-by", required=True)
    n.add_argument("--approved-on", required=True, help="the date of the approval")
    n.add_argument("--approval-quote", required=True, help="the approval, word for word")
    d = sub.add_parser("dry-run", help="record what a run of the set would do (deletes nothing)")
    d.add_argument("--set", required=True)
    d.add_argument("--csv", required=True)
    l_ = sub.add_parser("live", help="refused: the delete step is not built")
    l_.add_argument("--set")
    sub.add_parser("list", help="the recorded sets")
    args = ap.parse_args(argv)
    {"new-set": new_set, "dry-run": dry_run, "live": live, "list": list_sets}[args.cmd](args)


if __name__ == "__main__":
    main()
