"""The 30-day notice: who is due one, the file for the CRM, and the record of every batch and the day it was sent
(D-0210, D-0211, 21 December 2026).

Dan: "I need a way that I can export a list of all of the students who graduated last week + their supervisors - where
they used to be in the student group and now are not - so I can import them into our CRM so I can send them a message
that they have 30 days to handle their data before it is deleted. This is our notification step."

Who is due, the file's columns and the batch id are worked out in dashboard/queries.py (notice_due), the same code the
site's Notices page uses, so a file made here and one downloaded from the site are the same for the same day.

The record (one place per fact):
  DELETE_Notice      one row per recipient per batch: the batch id, when it was exported, from where (this command, a
                     file downloaded from the site, or the site's "Mark as sent"), the account, the recipient's address
                     and role (student or supervisor), the student's address, Entra status and holdings, and the rule.
                     No names: the file has them, the ledger needs only the addresses.
  DELETE_NoticeSent  one row per batch: the day it was sent, and the deadline, that day plus 30 (3A: the 30 days start
                     when the send is recorded, never on export).
Both are append-only, in the deletion ledger (data/lifeboat-check.duckdb, --db), and are copied with the rest of the
ledger into the cluster's Postgres, schema ledger (tools/ledger_pg.py), where the site reads them.

The site can record a send too (2B, the "Mark as sent" button), into its own Postgres schema site_write: the ledger
schema is replaced whole by every copy from here, so the site cannot write there. Those rows are an inbox: every
command here first copies any new ones into the ledger (pull), so the ledger stays the one record, and the site shows its
own row only until the ledger has one for that batch. A batch already sent in either place cannot be sent again.

Reads Postgres (through the port-forward, read-only) and writes only the ledger file. Never touches ArcGIS Online. The
file it writes names people: it goes under reports/ (never committed), and stays on a university-managed computer.

    python tools/notice.py due                          who is due now (counts; --show lists them)
    python tools/notice.py export                       write the CRM file and record the batch
    python tools/notice.py record --csv <file>          record a file downloaded from the site's Notices page
    python tools/notice.py sent --batch <id> --on YYYY-MM-DD    record the day the batch was sent; the deadline follows
    python tools/notice.py pull                         copy the site's "Mark as sent" records into the ledger
    python tools/notice.py list                         every batch, its send date and deadline
"""
import argparse
import csv
import datetime
import getpass
import hashlib
import io
import os
import re
import socket
import sys

import duckdb

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "dashboard"), os.path.join(ROOT, "tools")]
import queries  # noqa: E402

BATCH_RE = re.compile(r"^N(\d{8})-[0-9a-f]{8}$")
EXPORT_COLUMNS = ["batch_id", "exported_at", "source", "source_file", "source_sha256", "role", "account_key", "recipient_email",
                  "student_email", "entra_status", "items", "groups_owned", "feature_gb", "file_gb", "rule", "recorded_at",
                  "recorded_by", "machine"]
SENT_COLUMNS = ["batch_id", "sent_on", "deadline", "recorded_at", "recorded_by", "source", "machine"]
SCHEMA = [
    """CREATE TABLE IF NOT EXISTS DELETE_Notice (
        batch_id VARCHAR, exported_at TIMESTAMP, source VARCHAR, source_file VARCHAR, source_sha256 VARCHAR, role VARCHAR,
        account_key VARCHAR, recipient_email VARCHAR, student_email VARCHAR, entra_status VARCHAR, items INTEGER,
        groups_owned INTEGER, feature_gb DOUBLE, file_gb DOUBLE, rule VARCHAR, recorded_at TIMESTAMP, recorded_by VARCHAR,
        machine VARCHAR)""",
    """CREATE TABLE IF NOT EXISTS DELETE_NoticeSent (
        batch_id VARCHAR PRIMARY KEY, sent_on DATE, deadline DATE, recorded_at TIMESTAMP, recorded_by VARCHAR,
        source VARCHAR, machine VARCHAR)""",
]


def default_db():
    import ledger_pg
    return ledger_pg.LEDGER_DB


def connect(path):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    con = duckdb.connect(path)
    for s in SCHEMA:
        con.execute(s)
    return con


def lookup_day(batch_id):
    """The Entra lookup day a batch id was made from (N20261221-... -> 2026-12-21)."""
    m = BATCH_RE.match(batch_id or "")
    if not m:
        raise SystemExit(f"{batch_id!r} is not a notice batch id (N<yyyymmdd>-<8 hex>). Nothing was recorded.")
    return datetime.datetime.strptime(m.group(1), "%Y%m%d").date()


def recipients_of(due):
    """The ledger's rows for notice_due()'s recipients."""
    return [{"role": o["role"], "account_key": o["_key"].lower(), "recipient_email": o["email"], "student_email": o["student_email"],
             "entra_status": o["entra_status"], "items": o["items"], "groups_owned": o["groups_owned"],
             "feature_gb": o["feature_gb"], "file_gb": o["file_gb"]} for o in due["recipients"]]


def read_file(path):
    """(batch id, the file's rows, the ledger's rows, sha256) of a notice file from the site or from export. Refuses a
    file whose rows do not match its batch id (edited after download: the batch id is a hash of its rows)."""
    raw = open(path, "rb").read()
    found = list(csv.DictReader(io.StringIO(raw.decode("utf-8-sig"))))
    if not found:
        raise SystemExit(f"{path} has no rows. Nothing was recorded.")
    if list(found[0].keys()) != queries.NOTICE_COLUMNS:
        raise SystemExit(f"{path} is not a notice file from the site or from export (its columns differ). Nothing was recorded.")
    ids = {r_["notice_batch_id"] for r_ in found}
    if len(ids) != 1:
        raise SystemExit(f"{path} holds more than one batch id. Nothing was recorded.")
    batch_id = ids.pop()
    day = lookup_day(batch_id)
    file_rows = [{k: r_[k] for k in queries.NOTICE_COLUMNS[1:]} for r_ in found]
    if queries.notice_batch_id(file_rows, day) != batch_id:
        raise SystemExit(f"{path} does not match its batch id {batch_id}: it was changed after it was made. Record the file "
                         "as downloaded (a copy for the CRM may be edited; record the original). Nothing was recorded.")
    recips = [{"role": r_["role"], "account_key": r_["agol_account"].strip().lower(), "recipient_email": r_["email"],
               "student_email": r_["student_email"], "entra_status": r_["entra_status"], "items": int(r_["items"] or 0),
               "groups_owned": int(r_["groups_owned"] or 0), "feature_gb": float(r_["feature_gb"] or 0),
               "file_gb": float(r_["file_gb"] or 0)} for r_ in found]
    return batch_id, file_rows, recips, hashlib.sha256(raw).hexdigest()


def noticed(con, keys):
    """{account: batch id} for the given accounts already in a batch in this ledger."""
    keys = sorted({k.lower() for k in keys})
    if not keys:
        return {}
    return dict(con.execute("SELECT account_key, MIN(batch_id) FROM DELETE_Notice WHERE role = 'student' AND account_key IN "
                            f"({', '.join('?' * len(keys))}) GROUP BY account_key", keys).fetchall())


def record_batch(con, batch_id, recips, source, rule, exported_at=None, source_file="", sha="", recorded_by=None,
                 recorded_at=None, allow_overlap=False):
    """Records a batch's recipients in DELETE_Notice. Refuses a batch already recorded, and (unless allow_overlap: a
    send the site already recorded, which happened whatever the ledger says) one naming an account in another batch."""
    lookup_day(batch_id)
    if con.execute("SELECT 1 FROM DELETE_Notice WHERE batch_id = ?", [batch_id]).fetchone():
        raise SystemExit(f"Batch {batch_id} is recorded already. Nothing was recorded.")
    if not recips:
        raise SystemExit("The batch has nobody in it. Nothing was recorded.")
    before = noticed(con, [r_["account_key"] for r_ in recips if r_["role"] == "student"])
    if before and not allow_overlap:
        raise SystemExit(f"{len(before)} account(s) in this batch are in an earlier batch already ({', '.join(sorted(set(before.values())))}). "
                         "Make a new file (the site's list, or notice.py export, leaves them out). Nothing was recorded.")
    now = recorded_at or datetime.datetime.now()
    who, machine = recorded_by or getpass.getuser(), socket.gethostname()
    for r_ in recips:
        con.execute(f"INSERT INTO DELETE_Notice ({', '.join(EXPORT_COLUMNS)}) VALUES ({', '.join('?' * len(EXPORT_COLUMNS))})",
                    [batch_id, exported_at or now, source, source_file, sha, r_["role"], r_["account_key"], r_["recipient_email"],
                     r_["student_email"], r_["entra_status"], int(r_["items"] or 0), int(r_["groups_owned"] or 0),
                     float(r_["feature_gb"] or 0), float(r_["file_gb"] or 0), rule, now, who, machine])
    return len(recips), before


def record_sent(con, batch_id, sent_on, source="workstation", recorded_by=None, recorded_at=None, today=None):
    """Records the day a batch was sent, and its deadline (that day plus NOTICE_DAYS). Refuses a batch not recorded, one
    sent already, a day in the future, or one before the batch's lookup."""
    sent_on = sent_on if isinstance(sent_on, datetime.date) else parse_day(sent_on)
    today = today or datetime.date.today()
    if sent_on > today:
        raise SystemExit(f"{sent_on} is in the future: record the send once it has gone. Nothing was recorded.")
    if sent_on < lookup_day(batch_id):
        raise SystemExit(f"{sent_on} is before the batch's Entra lookup ({lookup_day(batch_id)}). Nothing was recorded.")
    if not con.execute("SELECT 1 FROM DELETE_Notice WHERE batch_id = ?", [batch_id]).fetchone():
        raise SystemExit(f"No batch {batch_id} in the ledger. Record it first (notice.py record --csv <file>, or export). "
                         "Nothing was recorded.")
    was = con.execute("SELECT sent_on, source FROM DELETE_NoticeSent WHERE batch_id = ?", [batch_id]).fetchone()
    if was:
        raise SystemExit(f"Batch {batch_id} was recorded as sent on {was[0]} ({was[1]}) already. Nothing was recorded.")
    deadline = sent_on + datetime.timedelta(days=queries.NOTICE_DAYS)
    con.execute(f"INSERT INTO DELETE_NoticeSent ({', '.join(SENT_COLUMNS)}) VALUES ({', '.join('?' * len(SENT_COLUMNS))})",
                [batch_id, sent_on, deadline, recorded_at or datetime.datetime.now(), recorded_by or getpass.getuser(), source,
                 socket.gethostname()])
    return deadline


def parse_day(text):
    try:
        return datetime.date.fromisoformat(str(text).strip())
    except ValueError:
        raise SystemExit(f"{text!r} is not a day (YYYY-MM-DD). Nothing was recorded.") from None


def pull(con, pg):
    """Copies into the ledger what the site's "Mark as sent" recorded (schema site_write) and the ledger does not have
    yet: each batch's recipients, then its send. pg: a read-only Postgres session. Returns (batches, sends, notes)."""
    def read(sql):
        try:
            cur = pg.execute(sql)
            cols = [d[0] for d in cur.description]
            return [{k: local(v) for k, v in zip(cols, row)} for row in cur.fetchall()]
        except Exception as e:
            if any(w in str(e).lower() for w in ("does not exist", "permission denied")):
                return None   # the site's write path is not set up (no schema site_write): nothing to copy
            raise
    exports = read("SELECT batch_id, exported_at, role, account_key, recipient_email, student_email, entra_status, items, "
                   "groups_owned, feature_gb, file_gb, rule, recorded_by FROM site_write.notice_export ORDER BY batch_id, account_key, role")
    sends = read("SELECT batch_id, sent_on, deadline, recorded_at, recorded_by FROM site_write.notice_sent ORDER BY recorded_at")
    notes, n_b, n_s = [], 0, 0
    by_batch = {}
    for r_ in exports or []:
        by_batch.setdefault(r_["batch_id"], []).append(r_)
    for bid, rs in by_batch.items():
        if con.execute("SELECT 1 FROM DELETE_Notice WHERE batch_id = ?", [bid]).fetchone():
            continue
        _, before = record_batch(con, bid, rs, "site", rs[0]["rule"], exported_at=rs[0]["exported_at"],
                                 recorded_by=f"site: {rs[0]['recorded_by']}", allow_overlap=True)
        n_b += 1
        if before:
            notes.append(f"batch {bid} (from the site) names {len(before)} account(s) also in {', '.join(sorted(set(before.values())))}")
    for s_ in sends or []:
        was = con.execute("SELECT sent_on FROM DELETE_NoticeSent WHERE batch_id = ?", [s_["batch_id"]]).fetchone()
        if was:
            if str(was[0]) != str(s_["sent_on"]):
                notes.append(f"batch {s_['batch_id']}: the site says sent {s_['sent_on']}, the ledger {was[0]}; the ledger's stands")
            continue
        if not con.execute("SELECT 1 FROM DELETE_Notice WHERE batch_id = ?", [s_["batch_id"]]).fetchone():
            notes.append(f"batch {s_['batch_id']}: sent on the site, but its recipients are in neither record")
            continue
        con.execute(f"INSERT INTO DELETE_NoticeSent ({', '.join(SENT_COLUMNS)}) VALUES ({', '.join('?' * len(SENT_COLUMNS))})",
                    [s_["batch_id"], s_["sent_on"], s_["deadline"], s_["recorded_at"], f"site: {s_['recorded_by']}", "site", "site"])
        n_s += 1
    return n_b, n_s, notes


def local(v):
    """A Postgres time with its zone as this computer's local time without one, as the ledger keeps times."""
    if isinstance(v, datetime.datetime) and v.tzinfo is not None:
        return v.astimezone().replace(tzinfo=None)
    return v


def batches(con):
    return con.execute("""
        SELECT n.batch_id, MIN(n.exported_at) AS exported_at, MIN(n.source) AS source,
               COUNT(*) FILTER (WHERE n.role = 'student') AS students, COUNT(*) FILTER (WHERE n.role = 'supervisor') AS supervisors,
               MIN(s.sent_on) AS sent_on, MIN(s.deadline) AS deadline
        FROM DELETE_Notice n LEFT JOIN DELETE_NoticeSent s USING (batch_id)
        GROUP BY n.batch_id ORDER BY MIN(n.exported_at)""").fetchall()


def _pg():
    import ledger_pg
    return ledger_pg.connect_read("agol notice")


def _pull_first(con, pg):
    n_b, n_s, notes = pull(con, pg)
    if n_b or n_s:
        print(f"From the site: {n_b} batch(es) and {n_s} send date(s) copied into the ledger.")
    for x in notes:
        print(f"  note: {x}")


def cmd_due(args):
    with _pg() as pg:
        due = queries.notice_due(pg, args.days)
    if due is None:
        raise SystemExit("The site's tables are not in Postgres yet.")
    show(due, args.show)


def show(due, names=False):
    st = due["students"]
    print(f"Entra lookup of {due['lookup_day']}: left a student group on or after {due['window_from']}.")
    print(f"  {due['candidates']} now alumni or former students with no current group; left out: {due['excluded']['owns_nothing']} own "
          f"nothing, {due['excluded']['protected']} protected, {due['excluded']['already_noticed']} in an earlier batch.")
    print(f"  Due a notice: {len(st)} ({sum(x['entra_status'] == 'alumni' for x in st)} alumni, "
          f"{sum(x['entra_status'] == 'former student' for x in st)} former students); supervisor on record for "
          f"{sum(1 for x in st if x['supervisor'])}, confirmed at the university for {sum(1 for x in st if x['supervisor_confirmed'])}.")
    print(f"  The file: {len(due['file_rows'])} rows, batch {due['batch_id']}.")
    if names:
        for x in st:
            print(f"    {x['agol_account']}  {x['entra_status']}  items {x['items']}  groups {x['groups_owned']}  "
                  f"supervisor {x['supervisor'] or '-'}{' (' + x['supervisor_check'] + ')' if x['supervisor'] else ''}")


def cmd_export(args):
    with connect(args.db) as con, _pg() as pg:
        _pull_first(con, pg)
        due = queries.notice_due(pg, args.days)
        if due is None:
            raise SystemExit("The site's tables are not in Postgres yet. Nothing was recorded.")
        # the ledger here may be ahead of its copy in Postgres (a copy that failed): leave out its batches' accounts too
        here = noticed(con, [o["_key"] for o in due["recipients"]])
        if here:
            due["recipients"] = [o for o in due["recipients"] if o["_key"].lower() not in here]
            due["students"] = [x for x in due["students"] if x["key"].lower() not in here]
            due["file_rows"] = queries.notice_file_rows(due["recipients"])
            due["batch_id"] = queries.notice_batch_id(due["file_rows"], due["lookup_day"]) if due["file_rows"] else None
        show(due)
        if not due["file_rows"]:
            print("Nobody is due a notice. Nothing was recorded.")
            return None
        out_dir = args.out or os.path.join(ROOT, "reports", "notices")
        os.makedirs(out_dir, exist_ok=True)
        path = os.path.join(out_dir, f"AGOL-notices_{due['batch_id']}.csv")
        text = queries.notice_csv(due["file_rows"], due["batch_id"])
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write(text)
        sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
        record_batch(con, due["batch_id"], recipients_of(due), "workstation export", due["rule"], source_file=os.path.basename(path), sha=sha)
    print(f"Recorded batch {due['batch_id']} and wrote {path}")
    print("  It names people: keep it on a university-managed computer, never in a repository or an email.")
    print(f"  Once it is sent from the CRM: python tools/notice.py sent --batch {due['batch_id']} --on YYYY-MM-DD")
    return due["batch_id"]


def cmd_record(args):
    batch_id, file_rows, recips, sha = read_file(args.csv)
    with connect(args.db) as con:
        if not args.offline:
            with _pg() as pg:
                _pull_first(con, pg)
        day = lookup_day(batch_id)
        rule = queries.NOTICE_RULE.format(days=queries.NOTICE_WINDOW_DAYS, day=day)
        exported = datetime.datetime.fromtimestamp(os.path.getmtime(args.csv))   # when the file was downloaded
        n, _ = record_batch(con, batch_id, recips, "site file", rule, exported_at=exported, source_file=os.path.basename(args.csv), sha=sha)
    print(f"Recorded batch {batch_id}: {n} recipients ({sum(r_['role'] == 'student' for r_ in recips)} students). Nothing was sent.")
    print(f"  Once it is sent from the CRM: python tools/notice.py sent --batch {batch_id} --on YYYY-MM-DD")
    return batch_id


def cmd_sent(args):
    with connect(args.db) as con:
        if not args.offline:
            with _pg() as pg:
                _pull_first(con, pg)
        deadline = record_sent(con, args.batch, args.on)
    print(f"Recorded: batch {args.batch} sent on {parse_day(args.on)}. Deadline: {deadline} ({queries.NOTICE_DAYS} days).")
    return deadline


def cmd_pull(args):
    with connect(args.db) as con, _pg() as pg:
        n_b, n_s, notes = pull(con, pg)
    print(f"From the site: {n_b} batch(es) and {n_s} send date(s) copied into the ledger.")
    for x in notes:
        print(f"  note: {x}")


def cmd_list(args):
    with connect(args.db) as con:
        found = batches(con)
    if not found:
        print("No notice batch is recorded yet.")
    for b in found:
        print(f"{b[0]}  exported {str(b[1])[:16]} ({b[2]})  {b[3]} students, {b[4]} supervisors  "
              + (f"sent {b[5]}, deadline {b[6]}" if b[5] else "not sent yet"))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--db", default=None, help="the ledger file (default data/lifeboat-check.duckdb)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("due", help="who is due a notice now")
    d.add_argument("--days", type=int, default=queries.NOTICE_WINDOW_DAYS, help="left a student group within this many days of the newest lookup")
    d.add_argument("--show", action="store_true", help="list the accounts")
    e = sub.add_parser("export", help="write the CRM file under reports/notices and record the batch")
    e.add_argument("--days", type=int, default=queries.NOTICE_WINDOW_DAYS)
    e.add_argument("--out", help="the folder for the file (default reports/notices)")
    r_ = sub.add_parser("record", help="record a file downloaded from the site's Notices page")
    r_.add_argument("--csv", required=True)
    r_.add_argument("--offline", action="store_true", help="do not first copy the site's records (no port-forward)")
    s_ = sub.add_parser("sent", help="record the day a batch was sent; its deadline is that day plus 30")
    s_.add_argument("--batch", required=True)
    s_.add_argument("--on", required=True, help="the day it was sent, YYYY-MM-DD")
    s_.add_argument("--offline", action="store_true", help="do not first copy the site's records (no port-forward)")
    sub.add_parser("pull", help="copy the site's Mark as sent records into the ledger")
    sub.add_parser("list", help="every batch, its send date and deadline")
    args = ap.parse_args(argv)
    args.db = args.db or default_db()
    run = {"due": cmd_due, "export": cmd_export, "record": cmd_record, "sent": cmd_sent, "pull": cmd_pull, "list": cmd_list}[args.cmd]
    try:
        return run(args)
    finally:
        if args.cmd in ("export", "record", "sent", "pull"):
            import ledger_pg   # the ledger into Postgres, whatever happened (as delete_ledger.py); the file stays the record
            if ledger_pg.wanted(args.db):
                ledger_pg.push_file(args.db)


if __name__ == "__main__":
    main()
